"""Which view opens a chosen row of another view, from what the package declares.

A view that emits a cursor names what it can point at. The view of the same panel that consumes that cursor is
the one that opens it, so a package needs no code of its own to let a row be opened.
"""
from __future__ import annotations

from dataclasses import dataclass

from synth_code_plugins._sdk.contracts import Manifest

__all__ = ("Inspector", "inspector")


@dataclass(frozen=True, slots=True)
class Inspector:
    view: str
    channel: str


def inspector(manifest: Manifest, view_id: str) -> Inspector | None:
    """The view that opens a row of VIEW_ID. None when the row opens in the view itself."""
    shown = next((view for view in manifest.views if view.id == view_id), None)
    if shown is None or shown.consumes:
        return None
    return next((Inspector(view.id, channel) for channel in shown.emits for view in manifest.views
                 if view.panel == shown.panel and channel in view.consumes), None)
