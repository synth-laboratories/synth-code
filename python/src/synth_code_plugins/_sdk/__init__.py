"""Typed fixture SDK for the beta engine-v2 plugin boundary."""

from __future__ import annotations

from .callbacks import CallbackState
from .manifest import load_manifest
from .registry import FixturePlugin, PluginRegistry
from .surfaces import ContextSnapshot, Entrypoints, RenderedView, RenderRequest

__all__ = (
    "CallbackState",
    "ContextSnapshot",
    "Entrypoints",
    "FixturePlugin",
    "PluginRegistry",
    "RenderRequest",
    "RenderedView",
    "load_manifest",
)
