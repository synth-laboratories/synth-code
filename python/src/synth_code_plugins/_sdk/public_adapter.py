"""Keep optional public pack imports and renderer callbacks outside the authenticated CLI."""

from __future__ import annotations

import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path
from threading import Lock

from .backend_process import BackendRefused, invoke_backend
from .pack import Pack
from .surfaces import display_line

owner = ContextVar("pack_owner", default=None)
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pack-render")


def _invoke(name, verb, args, *, permissions=(), read_paths=()):
    with tempfile.TemporaryDirectory(prefix="pack-view-") as scratch:
        return invoke_backend(
            Path(sys.executable),
            Path(sys.base_prefix),
            "synth_code_plugins._sdk.adapter_worker",
            Path(scratch),
            permissions,
            {"version": 1, "pack": name, "verb": verb, "arguments": args},
            timeout=3,
            read_paths=read_paths,
        )


def _render_lines(reply, limit):
    from synth_code.views import Style, StyledLine

    if not isinstance(reply, dict) or set(reply) != {"lines"}:
        raise BackendRefused("plugin_ui_refused", "render", "protected_surface")
    rows = reply["lines"]
    if not isinstance(rows, list) or len(rows) > limit:
        raise BackendRefused("plugin_output_invalid", "render", "row_limit")
    lines = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise BackendRefused("plugin_output_invalid", "render", "row_shape")
        text, style, key = row
        if (
            not isinstance(text, str)
            or not isinstance(style, str)
            or not (key is None or isinstance(key, str))
        ):
            raise BackendRefused("plugin_output_invalid", "render", "row_type")
        try:
            style = Style(style)
        except ValueError as error:
            raise BackendRefused(
                "plugin_ui_refused", "render", "unknown_style"
            ) from error
        lines.append(
            StyledLine(
                display_line(text)[:2048],
                style,
                display_line(key)[:128] if key else None,
            )
        )
    return tuple(lines)


def _render_arguments(view, fact, live, context):
    return {
        "view": view,
        "fact": fact,
        "live": live,
        "density": context.density.value,
        "columns": context.columns,
        "rows": context.rows,
        "selected": context.selected_key,
    }


class _ViewRenderer:
    def __init__(self, name, authorize):
        self.authorize = authorize
        self.name = name
        self.lock = Lock()
        self.future = self.key = self.last_key = None
        self.lines = ()

    def __call__(self, view, fact, live, context):
        from synth_code.views import Style, StyledLine

        args = _render_arguments(view, fact, live, context)
        with self.lock:
            if self.future is not None and self.future.done():
                try:
                    self.lines = _render_lines(self.future.result(), self.key["rows"])
                except BackendRefused as error:
                    self.lines = (StyledLine(error.code, Style.ERROR),)
                except (TypeError, ValueError, KeyError, AttributeError):
                    self.lines = (StyledLine("plugin_output_invalid", Style.ERROR),)
                self.last_key, self.future = self.key, None
            if args == self.last_key:
                return self.lines
            if self.future is None:
                self.key = args
                self.future = _executor.submit(self._render, args)
            return (StyledLine("Loading", Style.MUTED),)

    def _render(self, args):
        self.authorize()
        return _invoke(self.name, "render", args)


class _Renderer:
    def __init__(self, name, views, authorize):
        self.views = {view.id: _ViewRenderer(name, authorize) for view in views}

    def __call__(self, view, fact, live, context):
        return self.views[view](view, fact, live, context)


def _unsupported(*_args):
    raise BackendRefused(
        "plugin_adapter_unavailable", "source", "isolated_feed_required"
    )


def load_public(name):
    import json

    from synth_code.plugin_commands import _latest

    from .backend_environment import bundled_backend, verified_environment

    scope = owner.get()
    if scope is None:
        return None
    client, workspace = scope
    if client.viewer is not None:
        return None
    previous = _latest(client, name)
    if not previous:
        return None
    grant = json.loads(previous["content"])
    if not grant.get("enabled"):
        return None
    backend = bundled_backend(name)
    if grant.get("digest") != backend.digest:
        raise BackendRefused("plugin_approval_invalid", "activate", "backend_changed")
    if not verified_environment(
        backend, Path.home() / ".synth-code" / "plugins" / "envs"
    ):
        return None
    description = _invoke(name, "describe", {})
    from functools import partial

    from synth_code.journal_glyph import journal_producer_path

    from .source_adapter import follow_public

    def require_grant():
        current = _latest(client, name)
        if (
            not current
            or current.get("content") != previous.get("content")
            or current.get("effect") != previous.get("effect")
        ):
            raise BackendRefused("plugin_disabled", "dispatch", "activation_changed")

    adapter = partial(
        follow_public,
        name,
        workspace,
        client.state.resolve(),
        journal_producer_path(client).resolve(),
        backend.manifest.permissions,
        require_grant,
    )
    return Pack(
        backend.manifest,
        description["schemas"],
        _unsupported,
        "",
        description["tiling"],
        adapter,
        description["receipts"],
        _Renderer(name, backend.manifest.views, require_grant),
        description["wire"],
    )

def scoped_render_pack(client, source, view, snapshot):
    """Load only the isolated renderer authorized by this native source-view grant."""
    from .backend_environment import PUBLIC_PACKS, bundled_backend, verified_environment

    registration = snapshot["registration"]
    name = registration["plugin"]
    if client.viewer is None or name not in PUBLIC_PACKS or registration["source"] != source:
        return None
    backend = bundled_backend(name)
    if snapshot.get("render_digest") != backend.digest or view not in registration.get("views", ()):
        return None
    if not any(item.id == view for item in backend.manifest.views):
        return None
    if not verified_environment(backend, Path.home() / ".synth-code/plugins/envs"):
        return None

    def authorize():
        current = client.send("source.snapshot", source=source, view_id=view)
        if current.get("render_digest") != backend.digest or current["registration"] != registration:
            raise BackendRefused("plugin_disabled", "render", "activation_changed")

    def render(requested_view, fact, live, context):
        if requested_view != view:
            raise BackendRefused("plugin_ui_refused", "render", "scoped_view_required")
        authorize()
        reply = _invoke(name, "render", _render_arguments(view, fact, live, context))
        authorize()
        return _render_lines(reply, context.rows)

    authorize()
    description = _invoke(name, "describe", {})
    authorize()
    return Pack(backend.manifest, description["schemas"], _unsupported, "",
                description["tiling"], _unsupported, False, render, description["wire"])
