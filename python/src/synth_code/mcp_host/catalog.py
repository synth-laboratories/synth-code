"""`tools/list` with caps, the vetted classification, a deterministic digest, pins and search."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
from collections import Counter
from pathlib import Path
from typing import Any, Final

from mcp import ClientSession
from mcp.types import PaginatedRequestParams

from ..limits import LIMITS
from ..native import product_version
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef, classify, policy_for


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def check_tool(raw: dict[str, Any]) -> None:
    name = raw.get("name")
    if not isinstance(name, str) or not name or "." in name or not name.isprintable() or any(c.isspace() for c in name):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "ambiguous tool name")
    if len(canonical(raw)) > LIMITS.mcp_host_stdout_bytes_max:
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "tool metadata exceeds host limit")
    for field in ("inputSchema", "outputSchema", "description", "input_schema", "output_schema"):
        if len(canonical(raw.get(field))) > LIMITS.mcp_schema_bytes_max:
            raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, f"tool {field} over mcp_schema_bytes_max")


async def list_tools(session: ClientSession) -> list[dict[str, Any]]:
    """Every page of `tools/list`, refusing loudly at the page, item, cursor and schema caps."""
    tools: list[dict[str, Any]] = []
    seen: set[str] = set()
    cursor: str | None = None
    for _page in range(LIMITS.mcp_catalog_pages_max):
        params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
        result = await session.list_tools(params=params)
        for tool in result.tools:
            raw = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
            check_tool(raw)
            if len(tools) >= LIMITS.mcp_catalog_tools_max:
                raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "catalog over mcp_catalog_tools_max tools")
            tools.append(raw)
        cursor = result.nextCursor
        if cursor is None:
            return tools
        if len(cursor.encode()) > LIMITS.mcp_catalog_cursor_bytes_max:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "tools/list cursor over mcp_catalog_cursor_bytes_max")
        if cursor in seen:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "tools/list repeated a cursor")
        seen.add(cursor)
    raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "catalog over mcp_catalog_pages_max pages")


def build(server: ServerDef, instructions: str, raw_tools: list[dict[str, Any]]) -> dict[str, Any]:
    if len(canonical(instructions)) > LIMITS.mcp_schema_bytes_max or len(raw_tools) > LIMITS.mcp_catalog_tools_max:
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "catalog exceeds metadata limit")
    for raw in raw_tools:
        check_tool(raw)
    policy = policy_for(server)
    tools = []
    for raw in sorted(raw_tools, key=lambda t: t["name"]):
        annotations = raw.get("annotations") or {}
        entry = {
            "name": raw["name"],
            "description": raw.get("description") or "",
            "input_schema": raw.get("inputSchema") or {"type": "object"},
            "annotations": annotations,
            "class": str(classify(policy, raw["name"], annotations)),
        }
        if raw.get("outputSchema") is not None:
            entry["output_schema"] = raw["outputSchema"]
        tools.append(entry)
    names = [t["name"] for t in tools]
    if len(set(names)) != len(names):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "tools/list returned duplicate tool names")
    digest = "sha256:" + hashlib.sha256(canonical({"identity": server.identity, "instructions": instructions, "tools": tools})).hexdigest()
    return {"ok": True, "server": server.id, "identity": server.identity, "digest": digest, "instructions": instructions, "tools": tools}


# The slim catalog's `description_line`: the first line, cut at this many characters.
DESCRIPTION_LINE_CHARS: Final = 200


def description_line(description: str) -> str:
    line = description.strip().split("\n", 1)[0].strip()
    return line if len(line) <= DESCRIPTION_LINE_CHARS else line[: DESCRIPTION_LINE_CHARS - 1] + "\u2026"


def slim_tool(entry: dict[str, Any]) -> dict[str, Any]:
    """A catalog entry without its schemas: what a model needs to pick a tool, then `describe` it."""
    return {"name": entry["name"], "class": entry["class"], "description_line": description_line(entry["description"])}


def response_bytes(response: dict[str, Any]) -> int:
    """The size `__main__.run` would write for this response (same serialization)."""
    return len(json.dumps(response, ensure_ascii=True, sort_keys=True).encode())


def _pin_dir(home: Home, server: ServerDef) -> Path:
    return home.private_dir(home.state / "catalogs" / server.id)


def _latest(server: ServerDef) -> str:
    """The file that a new turn reads. A bundled server changes with the product, so a list that another
    version kept is not used: the first call after an update would be refused as drift."""
    return f"latest-{product_version()}.json" if server.bundled else "latest.json"


def pin(home: Home, server: ServerDef, catalog: dict[str, Any]) -> None:
    directory = _pin_dir(home, server)
    name = catalog["digest"].removeprefix("sha256:")
    for target in (directory / f"{name}.json", directory / _latest(server)):
        tmp = directory / f".{target.name}.{secrets.token_hex(4)}.tmp"
        tmp.write_bytes(canonical(catalog))
        os.replace(tmp, target)


def forget_latest(home: Home, server: ServerDef) -> None:
    """Make the next `catalog` op fetch. A turn that pinned a digest still finds its own file."""
    (home.state / "catalogs" / server.id / _latest(server)).unlink(missing_ok=True)


def pinned(home: Home, server: ServerDef, digest: str | None) -> dict[str, Any] | None:
    directory = home.state / "catalogs" / server.id
    if digest is None:
        path = directory / _latest(server)
    else:
        name = digest.removeprefix("sha256:")
        if not re.fullmatch(r"[0-9a-f]{64}", name):
            return None
        path = directory / f"{name}.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or data.get("identity") != server.identity or data.get("server") != server.id:
        return None
    if len(canonical(data.get("instructions"))) > LIMITS.mcp_schema_bytes_max:
        return None
    if not isinstance(data.get("tools"), list) or len(data["tools"]) > LIMITS.mcp_catalog_tools_max:
        return None
    for tool in data["tools"]:
        check_tool(tool)
    return data


# Standard BM25 constants (Robertson/Zaragoza).
BM25_K1 = 1.2
BM25_B = 0.75
_TOKEN = re.compile(r"[a-z0-9]+")


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower().replace("_", " "))


def _hit(server: str, tool: dict[str, Any]) -> dict[str, Any]:
    return {"server": server, "tool": tool["name"], "description": description_line(tool["description"]), "class": tool["class"]}


def _exact(catalogs: list[dict[str, Any]], query: str, permits) -> list[dict[str, Any]]:
    """A query equal to a tool name, or to `server.tool`, names that tool: it ranks first."""
    wanted = query.strip()
    owner, dot, name = wanted.partition(".")
    return [
        _hit(catalog["server"], tool)
        for catalog in catalogs
        for tool in catalog["tools"]
        if permits(catalog["server"], tool["name"])
        and (not dot or catalog["server"] == owner)
        and tool["name"] == (name if dot else wanted)
    ]


def shown(catalogs: list[dict[str, Any]], always: dict[str, tuple[str, ...]], permits) -> list[dict[str, Any]]:
    """The empty-query answer: each server's curated always-shown tools that it lists and grants."""
    return [
        _hit(catalog["server"], tool)
        for catalog in catalogs
        for tool in catalog["tools"]
        if tool["name"] in always.get(catalog["server"], ()) and permits(catalog["server"], tool["name"])
    ]


def search(catalogs: list[dict[str, Any]], query: str, limit: int, permits) -> list[dict[str, Any]]:
    """Exact names first, then BM25 over tool names (weighted double) and full descriptions."""
    exact = _exact(catalogs, query, permits)
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]*[.][^.\s]+", query.strip()):
        return exact[:limit]
    named = {(hit["server"], hit["tool"]) for hit in exact}
    docs = []
    for catalog in catalogs:
        for tool in catalog["tools"]:
            if permits(catalog["server"], tool["name"]):
                name_terms = tokens(tool["name"])
                docs.append((catalog["server"], tool, Counter(name_terms * 2 + tokens(tool["description"]))))
    terms = set(tokens(query))
    if not docs or not terms:
        return exact[:limit]
    avg = sum(sum(d[2].values()) for d in docs) / len(docs)
    k1, b = BM25_K1, BM25_B
    scored = []
    for server, tool, counts in docs:
        length = sum(counts.values())
        score = 0.0
        for term in terms:
            df = sum(1 for d in docs if term in d[2])
            tf = counts.get(term, 0)
            if tf:
                idf = math.log(1 + (len(docs) - df + 0.5) / (df + 0.5))
                score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / avg))
        if score > 0 and (server, tool["name"]) not in named:
            scored.append((-score, server, tool["name"], tool))
    scored.sort(key=lambda row: row[:3])
    return [*exact, *(_hit(server, tool) for _s, server, _n, tool in scored)][:limit]
