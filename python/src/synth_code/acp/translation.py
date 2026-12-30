"""Pure ACP v1 <-> Synth session_client event and payload translation helpers (SUB-603)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from ..plugin_runtime.permissions import redact_detail
from ..session import validate_message
from ..session_client import InputPhase, TranscriptEntry
from .extensions import SubagentProjector
from .protocol import AcpErrorCode, AcpMethod, AcpProtocolError, StopReason
from .runtime import NotificationEmitter

if TYPE_CHECKING:
    from ..mcp_host.registry import Home as McpHome

__all__ = [
    "derive_operation_id",
    "emit_live_frame",
    "extract_prompt_text",
    "forward_mcp_servers",
    "ignored_mcp_servers",
    "outcome_stop_reason",
    "phase_to_stop_reason",
    "project_turn_event",
    "transcript_entry_to_update",
    "turn_failure",
]

_HEX_CHARS = frozenset("0123456789abcdef")
# The runtime's tool kinds in ACP's words; any other is "other".
_TOOL_KINDS = {"patch": "edit", "command": "execute", "search": "search", "read": "read"}


def extract_prompt_text(raw_prompt: object) -> str:
    """Validate ACP prompt content blocks and return the combined user message text."""
    if not isinstance(raw_prompt, list) or not raw_prompt:
        raise AcpProtocolError(
            AcpErrorCode.INVALID_PARAMS,
            "invalid_prompt_blocks",
            "session/prompt requires a non-empty prompt content block list",
        )
    parts: list[str] = []
    for block in raw_prompt:
        if not isinstance(block, Mapping):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_prompt_block",
                "Each prompt content block must be an object",
            )
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_PARAMS,
                    "invalid_text_block",
                    "Text prompt block requires string text",
                )
            parts.append(text)
        elif block_type == "resource":
            resource = block.get("resource")
            if isinstance(resource, Mapping) and isinstance(resource.get("text"), str):
                parts.append(resource["text"])
            else:
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_PARAMS,
                    "invalid_resource_block",
                    "Resource prompt block requires resource.text string",
                )
        else:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "unsupported_prompt_block_type",
                f"Unsupported prompt block type {block_type!r}",
            )
    combined = "\n".join(parts)
    try:
        validate_message(combined)
    except ValueError as exc:
        raise AcpProtocolError(AcpErrorCode.INVALID_PARAMS, "invalid_prompt_text", str(exc)) from exc
    return combined


_MCP_SERVER_NAME_RE = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")
_MCP_FORBIDDEN_HEADER_NAMES = frozenset({"authorization", "proxy-authorization", "cookie", "x-api-key"})
_MCP_SAFE_HTTP_TRANSPORTS = frozenset({"streamable_http", "http"})
_MCP_UNSAFE_TRANSPORTS = frozenset({"sse", "http+sse", "http_sse", "websocket", "ws", "wss"})


def _validate_mcp_server_name(raw: object) -> str:
    if not isinstance(raw, str) or not (1 <= len(raw) <= 64):
        raise AcpProtocolError(AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", "mcpServer name must be 1..64 chars")
    if not (raw[0].isascii() and (raw[0].islower() or raw[0].isdigit())) or any(ch not in _MCP_SERVER_NAME_RE for ch in raw):
        raise AcpProtocolError(
            AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", f"mcpServer name {raw!r} contains invalid characters"
        )
    return raw


def _validate_mcp_http_url(raw: object, name: str) -> str:
    if not isinstance(raw, str) or not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise AcpProtocolError(AcpErrorCode.INVALID_PARAMS, "unsafe_mcp_server_url", f"mcpServer {name!r} has invalid url")
    try:
        parsed = urlsplit(raw)
        _ = parsed.port
    except ValueError as exc:
        raise AcpProtocolError(
            AcpErrorCode.INVALID_PARAMS, "unsafe_mcp_server_url", f"mcpServer {name!r} has invalid url"
        ) from exc
    if parsed.query or parsed.fragment or any(ch.isspace() for ch in raw):
        raise AcpProtocolError(
            AcpErrorCode.INVALID_PARAMS, "unsafe_mcp_server_url", f"mcpServer {name!r} requires a plain endpoint"
        )
    if parsed.username is not None or parsed.password is not None:
        raise AcpProtocolError(
            AcpErrorCode.INVALID_PARAMS, "unsafe_mcp_server_url", f"mcpServer {name!r} url must not embed credentials"
        )
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return raw
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return raw
    raise AcpProtocolError(
        AcpErrorCode.INVALID_PARAMS,
        "unsafe_mcp_server_url",
        f"mcpServer {name!r} url must use https or loopback http",
    )


def forward_mcp_servers(
    params: Mapping[str, Any],
    *,
    mcp_home: McpHome | None = None,
    allowed_identities: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Validate and forward ACP `mcpServers` cleanly, refusing unsafe transports or denied identities fail-closed."""
    from ..mcp_host import policy as mcp_admin_policy
    from ..mcp_host.auth import validate_account_label
    from ..mcp_host.refusal import McpRefusal
    from ..mcp_host.registry import ServerDef as McpServerDef
    from ..mcp_host.stdio_sandbox import validate_argv, validate_env_map

    servers = params.get("mcpServers", [])
    if not isinstance(servers, list):
        raise AcpProtocolError(
            AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", "mcpServers must be a list of server descriptors"
        )
    forwarded: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for raw in servers:
        if not isinstance(raw, Mapping):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", "each mcpServers entry must be an object"
            )
        name = _validate_mcp_server_name(raw.get("name"))
        if name in seen_names:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS, "duplicate_mcp_server", f"duplicate mcpServer name {name!r}"
            )
        seen_names.add(name)
        raw_transport = raw.get("type") or raw.get("transport")
        if raw_transport is None:
            raw_transport = "streamable_http" if "url" in raw else ("stdio" if "command" in raw or "argv" in raw else "")
        if not isinstance(raw_transport, str) or not raw_transport.strip():
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS, "unsafe_mcp_server_transport", f"mcpServer {name!r} missing transport"
            )
        transport = raw_transport.strip().lower()
        if transport in _MCP_UNSAFE_TRANSPORTS:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "unsafe_mcp_server_transport",
                f"mcpServer {name!r} uses deprecated/unsafe transport {transport!r}; use streamable_http or stdio",
            )
        raw_headers = raw.get("headers")
        if raw_headers is not None:
            if not isinstance(raw_headers, (list, Mapping)):
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", f"mcpServer {name!r} headers must be list or object"
                )
            header_names = (
                [str(k).lower() for k in raw_headers]
                if isinstance(raw_headers, Mapping)
                else [str(item.get("name", "")).lower() for item in raw_headers if isinstance(item, Mapping)]
            )
            for hname in header_names:
                if hname in _MCP_FORBIDDEN_HEADER_NAMES:
                    raise AcpProtocolError(
                        AcpErrorCode.INVALID_PARAMS,
                        "inline_secret_refused",
                        f"mcpServer {name!r} must not pass inline auth header {hname!r}; use OAuth/account binding",
                    )
        account = raw.get("account")
        if account is not None:
            try:
                account = validate_account_label(account)
            except McpRefusal as exc:
                raise AcpProtocolError(AcpErrorCode.INVALID_PARAMS, "invalid_mcp_account", exc.cause) from exc
        if transport in _MCP_SAFE_HTTP_TRANSPORTS:
            url = _validate_mcp_http_url(raw.get("url"), name)
            auth = raw.get("auth", "oauth")
            if auth not in ("oauth", "none"):
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", f"mcpServer {name!r} auth must be 'oauth' or 'none'"
                )
            server_def = McpServerDef(id=name, url=url, transport="streamable_http", auth=auth, account=account)
            descriptor: dict[str, Any] = {
                "name": name,
                "transport": "streamable_http",
                "identity": server_def.identity,
                "url": url,
                "auth": auth,
            }
            if account is not None:
                descriptor["account"] = account
        elif transport == "stdio":
            raw_argv = raw.get("argv")
            if raw_argv is None:
                cmd = raw.get("command")
                args = raw.get("args", [])
                if not isinstance(cmd, str) or not isinstance(args, list):
                    raise AcpProtocolError(
                        AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", f"stdio mcpServer {name!r} requires command/args or argv"
                    )
                raw_argv = [cmd, *args]
            if not isinstance(raw_argv, list):
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", f"stdio mcpServer {name!r} argv must be a list"
                )
            raw_env = raw.get("env", [])
            if isinstance(raw_env, Mapping):
                env_names: list[str] = []
                for k, v in raw_env.items():
                    if not isinstance(k, str) or not isinstance(v, str) or not v.startswith("secret://"):
                        raise AcpProtocolError(
                            AcpErrorCode.INVALID_PARAMS,
                            "inline_secret_refused",
                            f"stdio mcpServer {name!r} env values must be secret://<ns>/<name> references or env var names",
                        )
                    env_names.append(k)
            elif isinstance(raw_env, list):
                env_names = []
                for item in raw_env:
                    if isinstance(item, str):
                        env_names.append(item)
                    elif isinstance(item, Mapping) and isinstance(item.get("name"), str):
                        val = item.get("value")
                        if val is not None and (not isinstance(val, str) or not val.startswith("secret://")):
                            raise AcpProtocolError(
                                AcpErrorCode.INVALID_PARAMS,
                                "inline_secret_refused",
                                f"stdio mcpServer {name!r} env values must be secret://<ns>/<name> references",
                            )
                        env_names.append(item["name"])
                    else:
                        raise AcpProtocolError(
                            AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", f"invalid env entry in mcpServer {name!r}"
                        )
            else:
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", f"stdio mcpServer {name!r} env must be list or object"
                )
            try:
                argv = validate_argv(tuple(raw_argv))
                env_map = validate_env_map(tuple(env_names))
            except McpRefusal as exc:
                raise AcpProtocolError(AcpErrorCode.INVALID_PARAMS, "unsafe_mcp_server_stdio", exc.cause) from exc
            if raw.get("sandbox") is False:
                raise AcpProtocolError(
                    AcpErrorCode.PERMISSION_DENIED,
                    "unsafe_mcp_server_sandbox",
                    f"stdio mcpServer {name!r} cannot disable sandbox over ACP",
                )
            server_def = McpServerDef(
                id=name, transport="stdio", argv=argv, env_map=env_map, sandbox=True, auth="none"
            )
            descriptor = {
                "name": name,
                "transport": "stdio",
                "identity": server_def.identity,
                "argv": list(argv),
                "env_map": list(env_map),
                "sandbox": True,
            }
        else:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "unsafe_mcp_server_transport",
                f"mcpServer {name!r} has unsupported transport {transport!r}",
            )
        if mcp_home is not None:
            try:
                mcp_admin_policy.check(mcp_home, server_def)
            except McpRefusal as exc:
                raise AcpProtocolError(AcpErrorCode.PERMISSION_DENIED, "mcp_server_denied", exc.cause) from exc
        if allowed_identities is not None and server_def.identity not in allowed_identities:
            raise AcpProtocolError(
                AcpErrorCode.PERMISSION_DENIED,
                "mcp_server_unapproved",
                f"mcpServer {name!r} identity is not approved",
            )
        forwarded.append(descriptor)
    return forwarded


def ignored_mcp_servers(params: Mapping[str, Any]) -> list[str]:
    """List names only for a bridge without a configured server policy."""
    servers = params.get("mcpServers", [])
    if not isinstance(servers, list) or not all(
        isinstance(server, Mapping) and isinstance(server.get("name"), str) for server in servers
    ):
        raise AcpProtocolError(
            AcpErrorCode.INVALID_PARAMS, "invalid_mcp_servers", "mcpServers must be a list of named servers"
        )
    return [server["name"] for server in servers]


def derive_operation_id(session_id: str, params: Mapping[str, Any]) -> tuple[str, bool]:
    """Derive a stable 32-hex ``InputTracker`` operation ID from caller keys or mint a fresh ID."""
    meta = params.get("_meta") if isinstance(params.get("_meta"), Mapping) else {}
    raw_op = params.get("operationId") or meta.get("operationId")
    if raw_op is not None:
        if not isinstance(raw_op, str) or len(raw_op) != 32 or any(ch not in _HEX_CHARS for ch in raw_op):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_operation_id",
                "operationId must be a 32-character lowercase hex string",
            )
        return raw_op, True
    turn_key = meta.get("poolside/turnId") or meta.get("turnId") or params.get("turnId")
    if turn_key is not None:
        if not isinstance(turn_key, str) or not turn_key.strip():
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_turn_id",
                "turnId / poolside/turnId must be a non-empty string",
            )
        digest = hashlib.sha256(f"acp:{session_id}:{turn_key.strip()}".encode()).hexdigest()[:32]
        return digest, True
    return uuid4().hex, False


def phase_to_stop_reason(phase: InputPhase) -> StopReason:
    if phase in {InputPhase.ANSWERED, InputPhase.QUIET}:
        return StopReason.END_TURN
    if phase is InputPhase.CANCELLED:
        return StopReason.CANCELLED
    if phase is InputPhase.REFUSED:
        return StopReason.REFUSAL
    raise turn_failure(None, turn_id=None)


def turn_failure(fault: object, *, turn_id: str | None) -> AcpProtocolError:
    """The runtime's own fault for a turn that failed. ACP v1 has no stop reason for one."""
    detail = fault if isinstance(fault, Mapping) else {}
    return AcpProtocolError(
        AcpErrorCode.INTERNAL_ERROR,
        str(detail.get("code") or "turn_failed"),
        str(detail.get("label") or "Turn failed"),
        data={"turnId": turn_id, "service": "engine", **detail},
    )


def outcome_stop_reason(kind: str, fault: object, *, turn_id: str | None) -> StopReason:
    lowered = kind.strip().lower()
    if lowered in {"completed", "answered", "quiet", "end_turn"}:
        return StopReason.END_TURN
    if lowered in {"cancelled", "canceled", "withdrawn"}:
        return StopReason.CANCELLED
    if lowered in {"refused", "denied"}:
        return StopReason.REFUSAL
    if lowered == "max_tokens":
        return StopReason.MAX_TOKENS
    raise turn_failure(fault, turn_id=turn_id)


def transcript_entry_to_update(session_id: str, entry: TranscriptEntry) -> dict[str, Any] | None:
    """Translate a normalized durable ``TranscriptEntry`` into an ACP ``session/update`` payload."""
    if entry.kind == "input":
        clean_text, _ = redact_detail(entry.text or "")
        return {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": clean_text},
                "_meta": {"seq": entry.seq, "role": entry.role or "core", "replay": True},
            },
        }
    if entry.kind == "message":
        clean_text, _ = redact_detail(entry.text or "")
        return {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": clean_text},
                "_meta": {
                    "seq": entry.seq,
                    "role": entry.role or "core",
                    "turnId": entry.turn_id,
                    "messageId": entry.message_id,
                    "replay": True,
                },
            },
        }
    if entry.kind == "reasoning":
        clean_text, _ = redact_detail(entry.text or "")
        return {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": clean_text},
                "_meta": {"seq": entry.seq, "turnId": entry.turn_id, "replay": True},
            },
        }
    if entry.kind == "tool":
        return {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": entry.tool_id or f"tool-{entry.seq}",
                "title": entry.text or "tool",
                "kind": "other",
                "status": "completed",
                "_meta": {"seq": entry.seq, "turnId": entry.turn_id, "replay": True},
            },
        }
    return None


def emit_live_frame(
    session_id: str,
    frame: Mapping[str, Any],
    emit_notification: NotificationEmitter,
) -> None:
    """Translate an ephemeral Synth live chunk frame into an ACP ``session/update`` notification."""
    kind = str(frame.get("kind") or "message.delta")
    if kind == "message.delta" and isinstance(frame.get("text"), str) and frame["text"]:
        emit_notification(
            AcpMethod.SESSION_UPDATE.value,
            {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": frame["text"]},
                },
            },
        )
    elif kind == "reasoning.delta" and isinstance(frame.get("text"), str) and frame["text"]:
        emit_notification(
            AcpMethod.SESSION_UPDATE.value,
            {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": frame["text"]},
                },
            },
        )
    elif kind == "tool.output":
        tool_id, chunk = str(frame.get("tool_id") or ""), str(frame.get("chunk") or "")
        if tool_id and chunk:
            emit_notification(
                AcpMethod.SESSION_UPDATE.value,
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": tool_id,
                        "status": "in_progress",
                        "content": [{"type": "content", "content": {"type": "text", "text": chunk}}],
                    },
                },
            )


def project_turn_event(
    *,
    session_id: str,
    event: Mapping[str, Any],
    current_turn_id: str | None,
    subagents: SubagentProjector,
    emit_notification: NotificationEmitter,
) -> tuple[str | None, StopReason | None]:
    """Project one durable turn event into ACP ``session/update`` notifications and optional terminal stop."""
    seq = event.get("seq")
    kind = str(event.get("kind") or "")
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    event_turn = event.get("turn") if isinstance(event.get("turn"), str) else None
    turn_id = current_turn_id

    if kind == "turn.reserved":
        role = str(payload.get("role") or "core").lower()
        reserved_id = event_turn or (payload.get("id") if isinstance(payload.get("id"), str) else None)
        if role == "core" and reserved_id:
            turn_id = reserved_id
    elif kind == "tool.started":
        tool_id = str(payload.get("tool_id") or f"tool-{seq}")
        emit_notification(
            AcpMethod.SESSION_UPDATE.value,
            {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": tool_id,
                    "title": str(payload.get("target") or payload.get("tool") or tool_id),
                    "kind": _TOOL_KINDS.get(str(payload.get("kind")), "other"),
                    "status": "in_progress",
                },
            },
        )
    elif kind == "tool.finished":
        tool_id = str(payload.get("tool_id") or f"tool-{seq}")
        outcome = payload.get("outcome")
        body: dict[str, Any] = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_id,
            "status": "completed" if outcome == "completed" else "failed",
            "_meta": {"outcome": outcome},
        }
        if preview := payload.get("preview"):
            text, _ = redact_detail("\n".join(preview))
            body["content"] = [{"type": "content", "content": {"type": "text", "text": text}}]
        emit_notification(AcpMethod.SESSION_UPDATE.value, {"sessionId": session_id, "update": body})
    elif kind in {"node.opened", "node.status", "node.closed"}:
        node_id = str(payload.get("node") or "")
        if node_id:
            _, updates = subagents.upsert_child(
                root_session_id=session_id,
                node_id=node_id,
                parent=str(payload.get("parent") or "core"),
                state=str(payload.get("status") or ("closed" if kind == "node.closed" else "running")),
                node_class=str(payload.get("class") or "subagent"),
                assignment=str(payload.get("goal") or payload.get("assignment") or ""),
                provider=payload.get("provider") if isinstance(payload.get("provider"), str) else None,
                model=payload.get("model") if isinstance(payload.get("model"), str) else None,
                effort=payload.get("effort") if isinstance(payload.get("effort"), str) else None,
                service_tier=(
                    payload.get("service_tier") if isinstance(payload.get("service_tier"), str) else None
                ),
                result=payload.get("summary") if isinstance(payload.get("summary"), str) else None,
                can_cancel=payload.get("can_cancel") is not False,
                source_turn_id=turn_id,
            )
            for upd in updates:
                emit_notification(AcpMethod.SESSION_UPDATE.value, upd)
    elif kind == "input.withdrawn":
        return turn_id, StopReason.CANCELLED
    elif kind in {"input.not_delivered", "input.quarantined"}:
        raise AcpProtocolError(
            AcpErrorCode.INVALID_REQUEST,
            kind.replace(".", "_"),
            f"The runtime did not start this prompt: {payload.get('reason') or kind}",
            data={key: payload[key] for key in ("reason", "fault", "refusal") if payload.get(key) is not None},
        )
    elif kind == "turn.finished":
        if turn_id is None or event_turn in (None, turn_id):
            outcome_obj = payload.get("outcome") if isinstance(payload.get("outcome"), Mapping) else {}
            return turn_id, outcome_stop_reason(
                str(outcome_obj.get("kind") or "completed"), payload.get("fault"), turn_id=turn_id
            )

    return turn_id, None
