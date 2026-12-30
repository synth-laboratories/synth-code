"""MCP Phase 4 resources and prompts ops with bounded pagination and result spill."""

from __future__ import annotations

import json
from typing import Any

import anyio
from mcp import ClientSession
from mcp.types import PaginatedRequestParams
from pydantic import AnyUrl

from ..limits import LIMITS
from .calls import spill
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef

__all__ = [
    "get_prompt",
    "list_prompts",
    "list_resources",
    "read_resource",
]


def _check_cursor(cursor: str | None, seen: set[str], label: str) -> str | None:
    if cursor is None:
        return None
    if len(cursor.encode()) > LIMITS.mcp_catalog_cursor_bytes_max:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"{label} cursor over mcp_catalog_cursor_bytes_max")
    if cursor in seen:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"{label} repeated a cursor")
    seen.add(cursor)
    return cursor


def _append_metadata(items: list[dict[str, Any]], item: dict[str, Any], used: int) -> int:
    size = len(json.dumps(item, ensure_ascii=True).encode())
    if size > LIMITS.mcp_schema_bytes_max:
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "listing entry over mcp_schema_bytes_max")
    used += size + 2
    if used > LIMITS.mcp_host_stdout_bytes_max or len(items) >= LIMITS.mcp_catalog_tools_max:
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "listing exceeds metadata limit")
    items.append(item)
    return used


async def list_resources(session: ClientSession, timeout: float) -> list[dict[str, Any]]:
    """Every page of `resources/list`, bounded by catalog page, item and cursor caps."""
    items: list[dict[str, Any]] = []
    used = 0
    seen: set[str] = set()
    cursor: str | None = None
    for _page in range(LIMITS.mcp_catalog_pages_max):
        params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
        with anyio.fail_after(timeout):
            result = await session.list_resources(params=params)
        for resource in result.resources:
            used = _append_metadata(items, resource.model_dump(mode="json", by_alias=True, exclude_none=True), used)
        cursor = _check_cursor(result.nextCursor, seen, "resources/list")
        if cursor is None:
            return items
    raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "resources over mcp_catalog_pages_max pages")


async def read_resource(
    home: Home, server: ServerDef, session: ClientSession, uri: str, timeout: float
) -> dict[str, Any]:
    """Read one MCP resource URI, spilling payloads above `mcp_result_bytes_max` to a 0600 file."""
    if not uri.strip():
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "resource uri must be non-empty")
    try:
        parsed = AnyUrl(uri)
    except ValueError as error:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"invalid resource uri {uri!r}: {error}") from None
    with anyio.fail_after(timeout):
        result = await session.read_resource(parsed)
    contents = [item.model_dump(mode="json", by_alias=True, exclude_none=True) for item in result.contents]
    body = json.dumps({"uri": uri, "contents": contents}, ensure_ascii=True).encode()
    response: dict[str, Any] = {
        "ok": True,
        "server": server.id,
        "uri": uri,
        "contents": contents,
        "bytes": len(body),
        "truncated": False,
        "spill_path": None,
    }
    if len(body) > LIMITS.mcp_result_bytes_max:
        head = body[: LIMITS.mcp_result_head_bytes].decode("utf-8", errors="ignore")
        response.update(
            contents=[{"uri": uri, "text": head}],
            truncated=True,
            spill_path=spill(home, server, body),
        )
    return response


async def list_prompts(session: ClientSession, timeout: float) -> list[dict[str, Any]]:
    """Every page of `prompts/list`, bounded by catalog page, item and cursor caps."""
    items: list[dict[str, Any]] = []
    used = 0
    seen: set[str] = set()
    cursor: str | None = None
    for _page in range(LIMITS.mcp_catalog_pages_max):
        params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
        with anyio.fail_after(timeout):
            result = await session.list_prompts(params=params)
        for prompt in result.prompts:
            used = _append_metadata(items, prompt.model_dump(mode="json", by_alias=True, exclude_none=True), used)
        cursor = _check_cursor(result.nextCursor, seen, "prompts/list")
        if cursor is None:
            return items
    raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "prompts over mcp_catalog_pages_max pages")


async def get_prompt(
    home: Home,
    server: ServerDef,
    session: ClientSession,
    name: str,
    arguments: object,
    timeout: float,
) -> dict[str, Any]:
    """Resolve one MCP prompt with optional `dict[str, str]` arguments and bounded spill."""
    if not name.strip():
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "prompt name must be non-empty")
    validated: dict[str, str] | None
    if arguments is None:
        validated = None
    elif isinstance(arguments, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in arguments.items()):
        validated = dict(arguments)
    else:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "prompt arguments must be a string-to-string object")
    with anyio.fail_after(timeout):
        result = await session.get_prompt(name, arguments=validated)
    messages = [msg.model_dump(mode="json", by_alias=True, exclude_none=True) for msg in result.messages]
    description = result.description or ""
    body = json.dumps({"description": description, "messages": messages}, ensure_ascii=True).encode()
    response: dict[str, Any] = {
        "ok": True,
        "server": server.id,
        "name": name,
        "description": description,
        "messages": messages,
        "bytes": len(body),
        "truncated": False,
        "spill_path": None,
    }
    if len(body) > LIMITS.mcp_result_bytes_max:
        head = body[: LIMITS.mcp_result_head_bytes].decode("utf-8", errors="ignore")
        response.update(
            description=description.encode()[: min(2048, LIMITS.mcp_result_head_bytes)].decode(errors="ignore"),
            messages=[{"role": "assistant", "content": {"type": "text", "text": head}}],
            truncated=True,
            spill_path=spill(home, server, body),
        )
    return response
