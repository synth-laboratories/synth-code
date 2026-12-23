"""A package's own view in the Mac panel: the lines of the terminal, and the rows that open.

The terminal's host and frame draw both, so the two never say different things. A row that another view of the
package opens carries that view's lines, and the window shows them on a click.
"""
from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from html import escape
from itertools import groupby

from synth_code_plugins._sdk.tools import runs_in_process

from .limits import LIMITS
from .plugin_host import SurfaceHost
from .source_view import SourceViewState, render_frame
from .view_inspector import inspector

__all__ = ("body", "draws_itself")


def draws_itself(registration: Mapping[str, object]) -> bool:
    """Whether the package that registered this source can draw its views here, without a process of its own."""
    plugin = registration.get("plugin")
    return isinstance(plugin, str) and runs_in_process(plugin)


def body(snapshot: Mapping[str, object], source: str, view: str, panel: str) -> str:
    host = SurfaceHost()
    host.snapshot(snapshot)
    lines = partial(_lines, host, source, view, snapshot["view"], panel)
    shown = host.sources.get(source)
    opens = shown is not None and inspector(shown.pack.manifest, view) is not None
    parts = []
    for key, rows in groupby(lines(SourceViewState()), key=lambda line: line.key):
        text = escape("\n".join(row.text for row in rows))
        if key is None or not opens:
            parts.append(f"<pre>{text}</pre>")
            continue
        opened = escape("\n".join(row.text for row in lines(SourceViewState(selected_key=key, inspecting=key))))
        parts.append(f"<details><summary>{text}</summary><pre>{opened}</pre></details>")
    return "".join(parts)


def _lines(host: SurfaceHost, source: str, view: str, scoped: Mapping[str, object], panel: str, state: SourceViewState):
    rows, columns = LIMITS.plugin_host_pins_max, LIMITS.swift_panel_columns
    return render_frame(host, source, view, scoped, rows, columns, state, panel).all_lines
