"""The block tools on the panel MCP server. Their input schemas come from `blocks.METHODS`."""
from __future__ import annotations

from collections.abc import Callable

from mcp.server.fastmcp.tools import Tool
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
from mcp.types import ToolAnnotations
from pydantic import ConfigDict

from .block_session import call_block, list_blocks, read_block, summary
from .blocks import METHODS, BlockId, BlockRefused, DataRevision, describe
from .client import Client
from .surface_graph import ActorKind

__all__ = ["block_tools", "call_schema"]

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_VIEW = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)


class _Arguments(ArgModelBase):
    model_config = ConfigDict(extra="forbid", strict=True)


class _List(_Arguments):
    pass


class _Describe(_Arguments):
    block: str


class _Call(_Arguments):
    block: str
    data_revision: str
    method: str
    args: dict[str, object]


def call_schema() -> dict[str, object]:
    methods = [method.to_json() for method in METHODS]
    return {
        "type": "object", "additionalProperties": False, "required": list(_Call.model_fields),
        "properties": {
            "block": {"type": "string", "description": "Block id"},
            "data_revision": {"type": "string", "description": "From block_list or block_describe"},
            "method": {"type": "string", "enum": [method["name"] for method in methods]},
            "args": {"anyOf": [{"title": method["name"], "description": method["title"], **method["args"]}
                               for method in methods]},
        },
    }


def _tool(run: Callable[..., dict[str, object]], arguments: type[_Arguments], schema: dict[str, object],
          annotations: ToolAnnotations) -> Tool:
    built = Tool.from_function(run, annotations=annotations, structured_output=True)
    checked = built.fn_metadata.model_copy(update={"arg_model": arguments})
    return built.model_copy(update={"parameters": schema, "fn_metadata": checked})


def block_tools(client: Client, check_binding: Callable[[], object]) -> list[Tool]:
    """Three tools for the bound run's own panels. Each checks the binding first."""
    def answer(read: Callable[[], dict[str, object]]) -> dict[str, object]:
        check_binding()
        try:
            return {"run": client.run, **read()}
        except BlockRefused as refused:
            raise ValueError(f"{refused.code.value}: {refused}") from refused

    def block_list() -> dict[str, object]:
        """List the data panels in this session."""
        return answer(lambda: {"blocks": [summary(block) for block in list_blocks(client)]})

    def block_describe(block: str) -> dict[str, object]:
        """Read one panel's visible rows, view and methods."""
        return answer(lambda: {"block": describe(read_block(client, BlockId(block)))})

    def block_call(block: str, data_revision: str, method: str, args: dict[str, object]) -> dict[str, object]:
        """Filter, sort or select in one panel, or propose a message. Nothing is sent."""
        def run() -> dict[str, object]:
            reply = call_block(client, BlockId(block), method, args, actor=ActorKind.AGENT,
                               seen=DataRevision(data_revision))
            return {"answer": reply.answer.to_json(), "block": describe(reply.block)}

        return answer(run)

    return [
        _tool(block_list, _List, _List.model_json_schema(), _READ),
        _tool(block_describe, _Describe, _Describe.model_json_schema(), _READ),
        _tool(block_call, _Call, call_schema(), _VIEW),
    ]
