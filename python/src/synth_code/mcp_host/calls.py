"""`call`: schema-checked invocation against the pinned catalog, with result caps and spill."""

from __future__ import annotations

import json
import os
import secrets
from typing import Any

import anyio
import jsonschema
from mcp import ClientSession

from ..limits import LIMITS
from .catalog import build, forget_latest, list_tools, pinned
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef


def pinned_tool(home: Home, server: ServerDef, digest: str, tool: str) -> dict[str, Any]:
    catalog = pinned(home, server, digest)
    if catalog is None:
        raise McpRefusal(Code.CATALOG_DRIFT, Stage.CATALOG, f"no pinned catalog {digest!r}; re-run catalog")
    for entry in catalog["tools"]:
        if entry["name"] == tool:
            return entry
    raise McpRefusal(Code.TOOL_UNKNOWN, Stage.CATALOG, f"tool {tool!r} is not in the pinned catalog")


def check_arguments(entry: dict[str, Any], arguments: object) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "arguments must be a JSON object")
    try:
        jsonschema.validate(arguments, entry["input_schema"])
    except jsonschema.ValidationError as error:
        path = "/".join(str(p) for p in error.absolute_path) or "(root)"
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"{path}: {error.message}") from None
    except jsonschema.SchemaError as error:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"pinned schema invalid: {error.message}") from None
    return arguments


async def check_live_digest(home: Home, session: ClientSession, server: ServerDef, instructions: str, digest: str) -> None:
    live = build(server, instructions, await list_tools(session))
    if live["digest"] != digest:
        forget_latest(home, server)  # or every later turn would pin the same stale catalog
        raise McpRefusal(Code.CATALOG_DRIFT, Stage.CATALOG, f"server catalog is now {live['digest']}; re-pin before calling")


def spill(home: Home, server: ServerDef, body: bytes) -> str:
    directory = home.private_dir(home.state / "spill" / server.id)
    path = directory / f"{secrets.token_hex(8)}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(body)
    return str(path)


def shape(home: Home, server: ServerDef, entry: dict[str, Any], result: Any) -> dict[str, Any]:
    content = [block.model_dump(mode="json", by_alias=True, exclude_none=True) for block in result.content]
    structured = result.structuredContent
    if structured is not None and not result.isError and entry.get("output_schema") is not None:
        try:
            jsonschema.validate(structured, entry["output_schema"])
        except jsonschema.ValidationError as error:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"structuredContent violates outputSchema: {error.message}") from None
    body = json.dumps({"content": content, "structured": structured}, ensure_ascii=True).encode()
    response: dict[str, Any] = {
        "ok": True, "is_error": bool(result.isError), "content": content, "structured": structured,
        "bytes": len(body), "truncated": False, "spill_path": None,
    }
    if len(body) > LIMITS.mcp_result_bytes_max:
        head = body[: LIMITS.mcp_result_head_bytes].decode("utf-8", errors="ignore")
        response.update(
            content=[{"type": "text", "text": head}], structured=None,
            truncated=True, spill_path=spill(home, server, body),
        )
    return response


async def call(
    session: ClientSession, entry: dict[str, Any], arguments: dict[str, Any], timeout: float, meta: dict[str, Any] | None
) -> Any:
    """`meta` is the host's own word on who is asking (`bundled.caller_meta`), never the model's."""
    with anyio.fail_after(timeout):
        return await session.call_tool(entry["name"], arguments, meta=meta)
