"""Typed fixture SDK for the beta engine-v2 plugin boundary."""

from __future__ import annotations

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


def __getattr__(name: str):
    if name == "CallbackState":
        from .callbacks import CallbackState

        globals()[name] = CallbackState
        return CallbackState
    if name == "load_manifest":
        from .manifest import load_manifest

        globals()[name] = load_manifest
        return load_manifest
    if name in ("FixturePlugin", "PluginRegistry"):
        from . import registry

        value = getattr(registry, name)
        globals()[name] = value
        return value
    if name in ("ContextSnapshot", "Entrypoints", "RenderRequest", "RenderedView"):
        from . import surfaces

        value = getattr(surfaces, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
