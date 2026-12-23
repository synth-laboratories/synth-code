"""The same Rex actions as MCP tools, for one named pane. A person's own actions stay in Rex."""
from __future__ import annotations

import json

from .rex_actions import CATALOGUE, Gesture, RexActionRefused
from .rex_scope import Place

__all__ = ["serve", "tools"]


def tools() -> list[dict[str, object]]:
    return [{"name": action.name, "title": action.title, "description": action.summary, "inputSchema": action.schema(),
             "annotations": {"readOnlyHint": action.reads_only, "openWorldHint": False}}
            for action in CATALOGUE if action.gesture is Gesture.ANY]


def serve(place: Place) -> None:
    import anyio
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import CallToolResult, TextContent, Tool

    from .rex_action_run import run

    server = Server("synth-code-rex")

    @server.list_tools()
    async def _list() -> list[Tool]:
        return [Tool.model_validate(tool) for tool in tools()]

    @server.call_tool(validate_input=False)
    async def _call(name: str, arguments: dict[str, object]) -> CallToolResult:
        try:
            body, failed = await anyio.to_thread.run_sync(run, name, arguments or {}, place), False
        except RexActionRefused as refusal:
            body, failed = {"error": refusal.payload()}, True
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(body))], isError=failed)

    async def main() -> None:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    anyio.run(main)
