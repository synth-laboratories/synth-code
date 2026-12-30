"""MCP host (MCP_PLAN.md §4.2, §8): server registry, OAuth, sessions, catalogs and calls, on the host only.

The CLI reaches this package only through `edition.require_feature(Feature.MCP)`. `parsers` and
`run_cli` import no `mcp` SDK module at import time.
"""

from .cli import chq_parsers, parsers, run_chq_cli, run_cli

__all__ = ["chq_parsers", "parsers", "run_chq_cli", "run_cli"]
