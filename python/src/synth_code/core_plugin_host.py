"""Native entry point for local read-only SDK tools."""

from __future__ import annotations

from .plugin_runtime.core_tools import main

__all__ = ["main"]

if __name__ == "__main__":
    raise SystemExit(main())
