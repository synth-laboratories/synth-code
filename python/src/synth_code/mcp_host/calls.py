"""`call`: schema-checked invocation against the pinned catalog, with result caps and spill."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

import anyio
import jsonschema
from mcp import ClientSession

from ..limits import LIMITS
from .catalog import build, forget_latest, list_tools, pinned
from .live_20260728 import MAX_MRTR_ROUNDS
from .modern_client import DiscoverResult
from .mrtr import (
    DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS,
    MrtrContinuation,
    MrtrDecision,
    MrtrHandler,
    MrtrPrompt,
    PendingMrtrRecord,
    format_mrtr_text_fallback,
    normalize_sha256_digest,
)
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef, Workspace

TOOLS_CHANGED = (
    "The server changed its tools after this turn read their list. Nothing was called. "
    "The next turn reads the new list, so ask again then."
)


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


async def check_live_digest(
    home: Home,
    session: ClientSession | None,
    server: ServerDef,
    instructions: str,
    digest: str,
    *,
    discover_result: DiscoverResult | None = None,
) -> None:
    if discover_result is not None:
        live_digest = discover_result.digest
    else:
        if session is None:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "missing active MCP session for live digest check")
        live_digest = build(server, instructions, await list_tools(session))["digest"]
    if live_digest != digest:
        forget_latest(home, server)  # or every later turn would pin the same stale catalog
        raise McpRefusal(Code.CATALOG_DRIFT, Stage.CATALOG, TOOLS_CHANGED)


SPILL_FILE_BYTES_MAX: Final = LIMITS.mcp_run_output_bytes_max
SPILL_DIR_FILES_MAX: Final = 64
SPILL_DIR_BYTES_MAX: Final = 16 * LIMITS.mcp_run_output_bytes_max

# Enforce the hard storage ceiling before applying the rolling retention policy.
_SPILL_BYTES_MAX = SPILL_FILE_BYTES_MAX
_SPILL_QUOTA = SPILL_DIR_BYTES_MAX
_SPILL_FILES_MAX = 512


def spill(home: Home, server: ServerDef, body: bytes) -> str:
    if len(body) > min(SPILL_FILE_BYTES_MAX, _SPILL_BYTES_MAX):
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.RESULT, "MCP result exceeds spill limit")
    directory = home.private_dir(home.state / "spill" / server.id)
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries: list[tuple[int, Path]] = []
        total = len(body)
        with os.scandir(directory) as files:
            for count, item in enumerate(files, 1):
                meta = item.stat(follow_symlinks=False)
                total += meta.st_size
                if count >= _SPILL_FILES_MAX or total > min(_SPILL_QUOTA, SPILL_DIR_BYTES_MAX):
                    raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.RESULT, "MCP server spill quota reached")
                if stat.S_ISREG(meta.st_mode) and item.name.endswith(".json"):
                    entries.append((meta.st_mtime_ns, Path(item.path)))
        for _, oldest in sorted(entries)[:max(0, len(entries) + 1 - SPILL_DIR_FILES_MAX)]:
            oldest.unlink()
        return _write_spill(directory, body)
    finally:
        os.close(lock)


def _write_spill(directory: Path, body: bytes) -> str:
    path = directory / f"{secrets.token_hex(8)}.json"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            fd = -1
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        raise
    return str(path)


def _shape_parts(
    home: Home,
    server: ServerDef,
    entry: dict[str, Any],
    content: list[dict[str, Any]],
    structured: Any,
    is_error: bool,
) -> dict[str, Any]:
    if structured is not None and not is_error and entry.get("output_schema") is not None:
        try:
            jsonschema.validate(structured, entry["output_schema"])
        except jsonschema.ValidationError as error:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"structuredContent violates outputSchema: {error.message}") from None
    body = json.dumps({"content": content, "structured": structured}, ensure_ascii=True).encode()
    response: dict[str, Any] = {
        "ok": True, "is_error": bool(is_error), "content": content, "structured": structured,
        "bytes": len(body), "truncated": False, "spill_path": None,
    }
    if len(body) > LIMITS.mcp_result_bytes_max:
        head = body[: LIMITS.mcp_result_head_bytes].decode("utf-8", errors="ignore")
        response.update(
            content=[{"type": "text", "text": head}], structured=None,
            truncated=True, spill_path=spill(home, server, body),
        )
    return response


def shape(home: Home, server: ServerDef, entry: dict[str, Any], result: Any) -> dict[str, Any]:
    if isinstance(result, Mapping):
        raw_content = result.get("content", [])
        if not isinstance(raw_content, list):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "tool result 'content' must be a list")
        content = [dict(block) for block in raw_content if isinstance(block, Mapping)]
        return _shape_parts(home, server, entry, content, result.get("structuredContent"), bool(result.get("isError", False)))
    content = [block.model_dump(mode="json", by_alias=True, exclude_none=True) for block in result.content]
    return _shape_parts(home, server, entry, content, result.structuredContent, bool(result.isError))


def extract_mrtr_payload(result: Any) -> Mapping[str, Any] | None:
    """Return the MRTR payload mapping when a tool reply carries `resultType == 'input_required'`."""
    if isinstance(result, Mapping):
        return result if result.get("resultType") == "input_required" else None
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, Mapping) and structured.get("resultType") == "input_required":
        return structured
    extra = getattr(result, "model_extra", None)
    if isinstance(extra, Mapping) and extra.get("resultType") == "input_required":
        return extra
    return None


def _headless_mrtr_response(prompt: MrtrPrompt, *, record: PendingMrtrRecord | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": True,
        "status": "input_required",
        "result_type": "input_required",
        "server": prompt.server_id,
        "tool": prompt.tool_name,
        "tool_class": str(prompt.tool_class),
        "request_state": prompt.request_state,
        "operation_digest_sha256": prompt.operation_digest_sha256,
        "revision": prompt.revision,
        "spend_cap_usd_micros": prompt.spend_cap_usd_micros,
        "response_format": prompt.response_format,
        "text_fallback": format_mrtr_text_fallback(prompt),
        "input_requests": [
            {
                "id": req.request_id,
                "kind": req.kind,
                "prompt": req.prompt,
                "required": req.required,
                **({"schema": req.schema} if req.schema is not None else {}),
            }
            for req in prompt.input_requests
        ],
    }
    if record is not None:
        out["clarification_id"] = record.clarification_id
        out["pending_status"] = record.status
    return out


def parse_mrtr_continuation(tool_name: str, raw: Mapping[str, Any]) -> MrtrContinuation:
    """Parse an explicit headless MRTR continuation resume payload (list- or dict-shaped `inputResponses`)."""
    state = raw.get("request_state") or raw.get("requestState")
    op_digest = raw.get("operation_digest_sha256") or raw.get("operationDigestSha256")
    revision = raw.get("revision")
    responses = raw.get("input_responses") if "input_responses" in raw else raw.get("inputResponses")
    if not isinstance(state, str) or not state.strip():
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "mrtr_continuation requires non-empty request_state")
    if not isinstance(op_digest, str) or not op_digest.strip():
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "mrtr_continuation requires operation_digest_sha256")
    if type(revision) is int and revision >= 0:
        rev_str = str(revision)
    elif isinstance(revision, str) and revision.strip():
        rev_str = revision.strip()
    else:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "mrtr_continuation requires revision")

    response_format = raw.get("response_format") or raw.get("responseFormat")
    if isinstance(responses, Mapping):
        if not responses or not all(isinstance(k, str) and k.strip() for k in responses):
            raise McpRefusal(
                Code.ARGUMENTS_INVALID, Stage.VALIDATE, "mrtr_continuation dict input_responses requires non-empty string keys"
            )
        normalized = tuple({"id": k.strip(), "value": v} for k, v in responses.items())
        fmt = str(response_format) if isinstance(response_format, str) and response_format in ("list", "dict") else "dict"
    elif isinstance(responses, list) and all(isinstance(item, Mapping) for item in responses):
        normalized = tuple(dict(item) for item in responses)
        fmt = str(response_format) if isinstance(response_format, str) and response_format in ("list", "dict") else "list"
    else:
        raise McpRefusal(
            Code.ARGUMENTS_INVALID, Stage.VALIDATE, "mrtr_continuation requires input_responses as a list or object"
        )
    return MrtrContinuation(
        tool_name=tool_name,
        request_state=state,
        operation_digest_sha256=op_digest,
        revision=rev_str,
        input_responses=normalized,
        response_format=fmt,
    )


async def call(
    session: ClientSession, entry: dict[str, Any], arguments: dict[str, Any], timeout: float, meta: dict[str, Any] | None
) -> Any:
    """`meta` is the host's own word on who is asking (`bundled.caller_meta`), never the model's."""
    with anyio.fail_after(timeout):
        return await session.call_tool(entry["name"], arguments, meta=meta)


async def call_with_mrtr(
    live: Any,
    home: Home,
    workspace: Workspace,
    server: ServerDef,
    entry: dict[str, Any],
    arguments: dict[str, Any],
    timeout: float,
    meta: dict[str, Any] | None,
    *,
    write: bool = False,
    decision_fn: Callable[[MrtrPrompt], MrtrDecision] | None = None,
    tranche_cap_usd_micros: int = DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS,
    expected_operation_digest: str | None = None,
    expected_revision: str | None = None,
    initial_continuation: MrtrContinuation | None = None,
) -> dict[str, Any]:
    """Invoke a tool on a live connection, routing `2026-07-28` MRTR `input_required` through `MrtrHandler`."""
    handler = MrtrHandler(home, workspace, tranche_cap_usd_micros=tranche_cap_usd_micros)
    continuation = initial_continuation
    if continuation is not None:
        if continuation.tool_name != entry["name"] or (
            expected_revision is not None and expected_revision != continuation.revision
        ) or (
            expected_operation_digest is not None
            and normalize_sha256_digest(expected_operation_digest)
            != normalize_sha256_digest(continuation.operation_digest_sha256)
        ):
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "MRTR continuation differs from expected operation")
        key = (server.identity, entry["name"], continuation.operation_digest_sha256, continuation.revision)
        record = handler.pending_store.verify_resumable(*key, request_state=continuation.request_state)
        if record.spend_cap_usd_micros is not None and record.spend_cap_usd_micros > tranche_cap_usd_micros:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "pending MRTR decision exceeds current cap")
        if workspace.role == "sideagent" and write:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "sideagent cannot resume mutating MRTR tool")
        required = {item["id"] for item in record.input_requests if item["required"]}
        allowed = {item["id"] for item in record.input_requests}
        provided = {
            item["id"] for item in continuation.input_responses
            if isinstance(item.get("id"), str) and "value" in item
        }
        if len(provided) != len(continuation.input_responses) or not required <= provided <= allowed:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "MRTR responses differ from pending prompts")
        # Claim authority before dispatch, including when a transport outcome is uncertain.
        handler.pending_store.mark_decided(*key, status="applied", request_state=continuation.request_state)
    rounds = 0
    while True:
        if live.modern is not None:
            raw_result: Any = await live.modern.call_tool_raw(
                entry["name"],
                arguments,
                timeout=timeout,
                meta=meta,
                continuation=continuation,
                write=write,
            )
        else:
            if live.session is None:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CALL, "missing active MCP session")
            call_meta = dict(meta or {})
            if continuation is not None:
                call_meta["mrtr"] = continuation.to_wire()
            raw_result = await call(live.session, entry, arguments, timeout, call_meta or None)

        mrtr_payload = extract_mrtr_payload(raw_result)
        if mrtr_payload is None:
            shaped = shape(home, server, entry, raw_result)
            if rounds > 0 and continuation is not None:
                shaped["mrtr_rounds"] = rounds
                shaped["operation_digest_sha256"] = continuation.operation_digest_sha256
                shaped["revision"] = continuation.revision
            return shaped

        prompt = handler.parse_input_required(
            server,
            entry["name"],
            mrtr_payload,
            annotations=entry.get("annotations"),
        )
        if prompt is None:
            return shape(home, server, entry, raw_result)
        pending_record = handler.record_pending(prompt)
        if decision_fn is None:
            return _headless_mrtr_response(prompt, record=pending_record)
        rounds += 1
        if rounds > MAX_MRTR_ROUNDS:
            raise McpRefusal(
                Code.TRANSPORT_FAILED,
                Stage.CALL,
                f"MRTR exceeded maximum round-trips ({MAX_MRTR_ROUNDS}) for {entry['name']!r}",
                retryable=False,
            )
        continuation = handler.resolve(
            server,
            prompt,
            decision_fn,
            expected_operation_digest=expected_operation_digest,
            expected_revision=expected_revision,
            consume_pending=True,
        )
