"""How a path of this computer is shown."""

from __future__ import annotations

from pathlib import Path

__all__ = ("home_relative",)


def home_relative(path: Path) -> str:
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)
