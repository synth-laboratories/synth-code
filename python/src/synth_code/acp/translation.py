"""Pure ACP v1 <-> Synth session_client event and payload translation helpers (SUB-603)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from ..plugin_runtime.permissions import redact_detail
from ..session import validate_message
from ..session_client import InputPhase, TranscriptEntry
from .extensions import SubagentProjector
from .protocol import AcpErrorCode, AcpMethod, AcpProtocolError, StopReason
from .runtime import NotificationEmitter

__all__ = [
    "derive_operation_id",
    "emit_live_frame",
    "extract_prompt_text",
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


def ignored_mcp_servers(params: Mapping[str, Any]) -> list[str]:
    """The MCP servers the host asked for. Synth Code runs only those in its own configuration."""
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
