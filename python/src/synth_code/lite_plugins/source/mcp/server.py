from __future__ import annotations

import importlib
import json
from pathlib import Path
import sqlite3
import sys

import core
import guidance
from core import check, encode
from guidance import instructions, next_step
from schema import InvalidArguments, schema

# A command started before an update can have the older core in memory.
STRUCTURED_REFUSAL = getattr(core, "RefusalError", None)
ERRORS = (ValueError, KeyError, TypeError, OSError, sqlite3.Error, OverflowError)
# Only the owner grants paths and chooses a reader. Index Lite records no events.
NOT_FOR_AGENTS = {"index": {"add", "remove", "reader", "events"}}


def tools(w, plugin):
    if not w.generation(plugin):
        return {}
    ops = importlib.import_module(plugin + "_lite").OPS
    return {
        plugin + "_" + op: {
            "name": plugin + "_" + op,
            "description": desc,
            "inputSchema": schema(plugin, op),
        }
        for op, desc in {**ops, "events": "Read events after an integer cursor"}.items()
        if op not in NOT_FOR_AGENTS.get(plugin, ())
    }


def respond(w, plugin, request):
    check(isinstance(request.get("params", {}), dict), "invalid_params")
    method = request.get("method")
    if method == "initialize":
        version = request.get("params", {}).get("protocolVersion")
        advice = instructions(plugin, enabled=bool(w.generation(plugin)))
        return {
            "protocolVersion": version
            if version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
            else "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": plugin + "-lite", "version": version_of(plugin)},
            **({"instructions": advice} if advice else {}),
        }
    if method == "ping":
        return {}
    catalog = tools(w, plugin)
    if method == "tools/list":
        return {"tools": list(catalog.values())}
    if method != "tools/call":
        return None
    try:
        params = request["params"]
        name = params["name"]
        check(name in catalog, "tool_unavailable")
        op = name.split("_", 1)[1]
        data = w.call(plugin, op, params.get("arguments", {}))
        advice = guidance.note(plugin, op, data) if hasattr(guidance, "note") else None
        texts = [encode(data), *([advice] if advice else [])]
        return {"content": [{"type": "text", "text": text} for text in texts], "isError": False}
    except ERRORS as error:
        return {"content": [{"type": "text", "text": encode(refusal(plugin, error))}], "isError": True}


def version_of(plugin):
    manifest = Path(__file__).resolve().parents[1] / "plugins" / f"{plugin}-lite" / "plugin.json"
    return json.loads(manifest.read_text())["version"]


def refusal(plugin, error):
    """The body of a refused call. The CLI prints it and MCP returns it as text."""
    if isinstance(error, InvalidArguments):
        return {"error": str(error), "next": error.usage}
    code = failure(error)
    advice = next_step(plugin, code)
    # Such as the line that a found text is on now.
    known = error.facts if type(error) is STRUCTURED_REFUSAL else {}
    return {"error": code} | known | ({"next": advice} if advice else {})


def failure(error):
    detail = str(error)
    return (
        detail
        if type(error) in (ValueError, STRUCTURED_REFUSAL) and detail.isidentifier()
        else "invalid_request_or_storage_error"
    )


def serve(w, plugin):
    while True:
        line = sys.stdin.buffer.readline(524289)
        if not line or len(line) > 524288:
            return
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            req = json.loads(line)
            check(isinstance(req, dict) and req.get("jsonrpc") == "2.0", "invalid_rpc")
            if "id" not in req:
                continue
            reply["id"] = req["id"]
            result = respond(w, plugin, req)
            if result is None:
                reply["error"] = {"code": -32601, "message": "Method not found"}
            else:
                reply["result"] = result
        except ERRORS:
            reply["error"] = {"code": -32600, "message": "Invalid request"}
        print(encode(reply), flush=True)
