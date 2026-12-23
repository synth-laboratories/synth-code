"""Which surface graph `synth-code surfaces` works on: the running session's own, else the one in the home folder."""
from __future__ import annotations

from pathlib import Path

from .client import Client
from .surface_runtime import refresh_session_panels

__all__ = ("surface_store",)


def surface_store(client: Client, home: Path) -> Path:
    if not (client.state / "agent.sock").exists():
        return home / "surfaces" / "graph.json"
    root = refresh_session_panels(client)
    return (client.state / "surfaces" if root is None else root) / "graph.json"
