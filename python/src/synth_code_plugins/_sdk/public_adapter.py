"""Keep optional public pack imports and renderer callbacks outside the authenticated CLI."""

from __future__ import annotations

import sys
import tempfile
from contextvars import ContextVar
from pathlib import Path
from threading import Lock

__all__ = ["decode_render_reply", "load_public", "owner", "scoped_render_pack"]

_ADAPTER_TIMEOUT_SECONDS = 3
# Each description and feed sample starts a cold sandbox; a sample also
# waits for the native fold. Rendering keeps its interactive deadline.
_GLYPH_FEED_TIMEOUT_SECONDS = 10
_GLYPH_FEED_VERBS = frozenset({"describe", "sample"})

owner = ContextVar("pack_owner", default=None)
_executor = None
_executor_lock = Lock()


def _get_executor():
    global _executor
    if _executor is None:
        with _executor_lock:
            if _executor is None:
                from concurrent.futures import ThreadPoolExecutor

                _executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pack-render")
    return _executor


def _backend_refused():
    cls = globals().get("BackendRefused")
    if cls is None:
        from .backend_process import BackendRefused as cls

        globals()["BackendRefused"] = cls
    return cls


def _invoke_backend():
    fn = globals().get("invoke_backend")
    if fn is None:
        from .backend_process import invoke_backend as fn

        globals()["invoke_backend"] = fn
    return fn


def decode_render_reply(reply, limit):
    from .render_wire import decode_render_reply as _decode

    return _decode(reply, limit)


def _pack_cls():
    cls = globals().get("Pack")
    if cls is None:
        from .pack import Pack as cls

        globals()["Pack"] = cls
    return cls


def __getattr__(name: str):
    if name == "invoke_backend":
        return _invoke_backend()
    if name == "BackendRefused":
        return _backend_refused()
    if name == "Pack":
        return _pack_cls()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _invoke(name, verb, args, *, permissions=(), read_paths=()):
    timeout = _ADAPTER_TIMEOUT_SECONDS
    if name in {"glyph", "containers"} and verb in _GLYPH_FEED_VERBS:
        timeout = _GLYPH_FEED_TIMEOUT_SECONDS
    with tempfile.TemporaryDirectory(prefix="pack-view-") as scratch:
        return _invoke_backend()(
            Path(sys.executable),
            Path(sys.base_prefix),
            "synth_code_plugins._sdk.adapter_worker",
            Path(scratch),
            permissions,
            {"version": 1, "pack": name, "verb": verb, "arguments": args},
            timeout=timeout,
            read_paths=read_paths,
        )


def _render_lines(reply, limit):
    return decode_render_reply(reply, limit).lines


def _render_arguments(view, fact, live, context):
    from synth_code.views import tier_width

    return {
        "view": view,
        "fact": fact,
        "live": live,
        "density": context.density.value,
        "columns": context.columns,
        "rows": context.rows,
        "selected": context.selected_key,
        "tier_columns": tier_width(context),
        **({"review_checks": context.review_checks}
           if view in {"glyph-job", "glyph-evidence"} and getattr(context, "review_checks", None) else {}),
        **({"review_criterion": context.review_criterion}
           if view in {"glyph-job", "glyph-evidence"} and getattr(context, "review_criterion", None) else {}),
    }


class _ViewRenderer:
    def __init__(self, name, authorize):
        self.authorize = authorize
        self.name = name
        self.lock = Lock()
        self.future = self.key = self.last_key = None
        self.lines = ()
        self.frame = None

    def __call__(self, view, fact, live, context):
        from synth_code.views import Style, StyledLine

        args = _render_arguments(view, fact, live, context)
        with self.lock:
            if self.future is not None and self.future.done():
                backend_refused = _backend_refused()
                try:
                    decoded = decode_render_reply(
                        self.future.result(), self.key["rows"]
                    )
                    self.lines = decoded.lines
                    self.frame = decoded if decoded.frame_ir is not None else None
                except backend_refused as error:
                    self.lines = (StyledLine(error.code, Style.ERROR),)
                    self.frame = None
                except (TypeError, ValueError, KeyError, AttributeError):
                    self.lines = (StyledLine("plugin_output_invalid", Style.ERROR),)
                    self.frame = None
                self.last_key, self.future = self.key, None
            if args == self.last_key:
                return self.frame if self.frame is not None else self.lines
            if self.future is None:
                self.key = args
                self.future = _get_executor().submit(self._render, args)
            return (StyledLine("Loading", Style.MUTED),)

    def _render(self, args):
        self.authorize()
        return _invoke(self.name, "render", args)


class _Renderer:
    def __init__(self, name, views, authorize):
        self.authorize = authorize
        self.views = {view.id: _ViewRenderer(name, authorize) for view in views}

    def __call__(self, view, fact, live, context):
        return self.views[view](view, fact, live, context)


def _unsupported(*_args):
    raise _backend_refused()(
        "plugin_adapter_unavailable", "source", "isolated_feed_required"
    )


def load_public(name):
    import json

    from synth_code.default_pack_seals import read_default_on_seal
    from synth_code.plugin_commands import _latest
    from synth_code.side_agents_preference import (
        SideAgentsPreferenceError,
        default_manifest_activation,
        preference_state_dir_for,
        resolve_pack_activation,
    )

    from .backend_environment import bundled_backend, plugin_envs_root, verified_environment

    backend_refused = _backend_refused()
    scope = owner.get()
    if scope is None:
        return None
    client, workspace = scope
    if client.viewer is not None:
        return None
    previous = _latest(client, name)
    envs_root = plugin_envs_root()
    if previous:
        grant = json.loads(previous["content"])
        if not grant.get("enabled"):
            return None
        backend = bundled_backend(name)
        if grant.get("digest") != backend.digest:
            raise backend_refused("plugin_approval_invalid", "activate", "backend_changed")
    else:
        try:
            pref_dir = preference_state_dir_for(client.state)
            enabled = resolve_pack_activation(name, default_manifest_activation(name), state_dir=pref_dir)
        except SideAgentsPreferenceError as error:
            raise backend_refused(error.code, "activate", error.detail) from error
        if not enabled:
            return None
        seal_entry = read_default_on_seal(client.state, name)
        if seal_entry is None or seal_entry["status"] != "sealed":
            return None
        backend = bundled_backend(name)
        if seal_entry["digest"] != backend.digest:
            return None
    if not verified_environment(backend, envs_root):
        return None
    description = _invoke(name, "describe", {})
    from functools import partial

    from synth_code.journal_glyph import journal_producer_path

    from .source_adapter import follow_public

    def require_grant():
        current = _latest(client, name)
        if previous is None:
            if current is not None:
                raise backend_refused("plugin_disabled", "dispatch", "activation_changed")
            try:
                still_enabled = resolve_pack_activation(
                    name,
                    default_manifest_activation(name),
                    state_dir=preference_state_dir_for(client.state),
                )
            except SideAgentsPreferenceError as error:
                raise backend_refused(error.code, "dispatch", error.detail) from error
            seal_now = read_default_on_seal(client.state, name)
            if not still_enabled or seal_now != {"status": "sealed", "digest": backend.digest}:
                raise backend_refused("plugin_disabled", "dispatch", "activation_changed")
            return
        if (
            not current
            or current.get("content") != previous.get("content")
            or current.get("effect") != previous.get("effect")
        ):
            raise backend_refused("plugin_disabled", "dispatch", "activation_changed")

    adapter = partial(
        follow_public,
        name,
        workspace,
        client.state.resolve(),
        journal_producer_path(client).resolve(),
        backend.manifest.permissions,
        require_grant,
    )
    return _pack_cls()(
        backend.manifest,
        description["schemas"],
        _unsupported,
        description["skill"] if name == "econ" else "",
        description["tiling"],
        adapter,
        description["receipts"],
        _Renderer(name, backend.manifest.views, require_grant),
        description["wire"],
    )

def _allowed_scoped_views(manifest, registration_views, view_id: str) -> frozenset[str]:
    """Views a scoped viewer grant for ``view_id`` may render.

    Always admits ``view_id`` itself, plus any companion inspector view on the same
    panel declared in the source registration that consumes a cursor channel emitted
    by ``view_id`` (for example, ``glyph-job`` -> ``glyph-evidence`` via ``trial``).
    """
    granted = next((item for item in manifest.views if item.id == view_id), None)
    if granted is None:
        return frozenset()
    registered = set(registration_views)
    emitted = set(granted.emits)
    allowed = {view_id}
    if emitted:
        for item in manifest.views:
            if (
                item.id in registered
                and item.panel == granted.panel
                and emitted.intersection(item.consumes)
            ):
                allowed.add(item.id)
    return frozenset(allowed)


def scoped_render_pack(client, source, view, snapshot):
    """Load only the isolated renderer authorized by this native source-view grant."""
    from .backend_environment import (
        PUBLIC_PACKS,
        bundled_backend,
        plugin_envs_root,
        verified_environment,
    )

    registration = snapshot["registration"]
    name = registration["plugin"]
    if client.viewer is None or name not in PUBLIC_PACKS or registration["source"] != source:
        return None
    backend = bundled_backend(name)
    registered_views = tuple(registration.get("views", ()))
    if snapshot.get("render_digest") != backend.digest or view not in registered_views:
        return None
    allowed_views = _allowed_scoped_views(backend.manifest, registered_views, view)
    if view not in allowed_views:
        return None
    if not verified_environment(backend, plugin_envs_root()):
        return None

    backend_refused = _backend_refused()

    def authorize():
        current = client.send("source.snapshot", source=source, view_id=view)
        if current.get("render_digest") != backend.digest or current["registration"] != registration:
            raise backend_refused("plugin_disabled", "render", "activation_changed")

    def render(requested_view, fact, live, context):
        if requested_view not in allowed_views:
            raise backend_refused("plugin_ui_refused", "render", "scoped_view_required")
        authorize()
        reply = _invoke(name, "render", _render_arguments(requested_view, fact, live, context))
        authorize()
        decoded = decode_render_reply(reply, context.rows)
        return decoded if decoded.frame_ir is not None else decoded.lines

    authorize()
    description = _invoke(name, "describe", {})
    authorize()
    return _pack_cls()(backend.manifest, description["schemas"], _unsupported, "",
                description["tiling"], _unsupported, False, render, description["wire"])
