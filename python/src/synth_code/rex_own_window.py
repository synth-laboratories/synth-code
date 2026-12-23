"""Give a detached panel a Rex window of its own, once, also when Rex's answer is lost.

Rex opens a window only with a new pane in it. That pane ends by itself if we stop half way. The key of the
window is written down before Rex is asked and dropped when the panel is in it, so a second attempt reaches
the same window and not another one. A server that lists no key for this method gets none.
"""
from __future__ import annotations

import secrets
from typing import Final

from . import rex_panels
from .companion.storage import canonical, decode, exclusive, read, replace
from .rex_layers import RexLayerClient, RexLayerError, RexTransportError, build_terminal_block_layout
from .rex_layouts import Fault, folder, refuse
from .rex_panels import Panel, Side

__all__ = ("move_to_own_window",)

_METHOD: Final = "session.new_window"


def _attempt(name: str, made: str | None) -> str | None:
    """The key of the window that is being made for this panel. With `made`, that attempt is over."""
    root = folder()
    with exclusive(root, "windows"):
        path = root / "windows.json"
        before = read(path)
        keys = {} if before is None else dict(decode(before))
        if made is None:
            keys.setdefault(name, "window-" + secrets.token_hex())
        elif keys.get(name) == made:
            del keys[name]
        replace(path, before, canonical(keys) if keys else None)
        return keys.get(name)


def _open(rex: RexLayerClient, panel: Panel, key: str | None) -> str:
    layout = build_terminal_block_layout(command=["/bin/sleep", "20"], label=panel.name, shell="none")
    fields = {"session_id": panel.session, "window_label": panel.name, "layout": layout, "focus": False}
    reply = rex.call(_METHOD, fields if key is None else fields | {"idempotency_key": key}, session_id=panel.session)
    match reply.get("block_ids"):
        case [str(first)]:
            return first
        case _:
            raise refuse(Fault.IN_DOUBT, f"Rex did not name the window it made for {panel.name}")


def move_to_own_window(rex: RexLayerClient, panel: Panel) -> None:
    session, name = panel.session, f"{panel.session}/{panel.child}"
    key = _attempt(name, None) if _METHOD in rex.schema().idempotent_creation_methods else None
    first = _open(rex, panel, key)
    if key is not None and first not in {row.block_id for row in rex.list_blocks(session)}:
        # The window of an earlier attempt has ended by itself.
        _attempt(name, key)
        key = _attempt(name, None)
        first = _open(rex, panel, key)
    try:
        rex_panels.move(rex, panel, first, Side.RIGHT)
    except RexLayerError as error:
        if key is not None and not isinstance(error, RexTransportError):
            _attempt(name, key)
        raise
    if key is not None:
        _attempt(name, key)
    rex.call("block.close", {"session_id": session, "block_id": first}, session_id=session)
