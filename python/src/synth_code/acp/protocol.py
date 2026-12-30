"""ACP v1 JSON-RPC 2.0 protocol contracts, capability negotiation, and root authorization (SUB-603).

Implements strict line-delimited JSON-RPC 2.0 framing, explicit capability negotiation
distinguishing standard ``clientCapabilities.subagents`` from Poolside's legacy
``_meta["subagent-transcript"]`` flag, and fail-closed authorized-root validation.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any

from ..plugin_runtime._permission_contracts import canonical_path, path_contained_in_any
from ..redact import redact, redact_value

__all__ = [
    "ACP_PROTOCOL_VERSION",
    "JSONRPC_VERSION",
    "MAX_ACP_FRAME_BYTES",
    "SYNTH_ACP_AGENT_NAME",
    "SYNTH_ACP_AGENT_TITLE",
    "AcpErrorCode",
    "AcpMethod",
    "AcpProtocolError",
    "AgentCapabilities",
    "AuthorizedRoots",
    "ClientCapabilities",
    "JsonRpcError",
    "JsonRpcNotification",
    "JsonRpcRequest",
    "JsonRpcResponse",
    "NegotiatedExtensions",
    "PermissionAuthority",
    "StopReason",
    "SubagentMode",
    "encode_jsonrpc_error",
    "encode_jsonrpc_notification",
    "encode_jsonrpc_request",
    "encode_jsonrpc_result",
    "negotiate_protocol_version",
    "parse_jsonrpc_line",
]

JSONRPC_VERSION = "2.0"
ACP_PROTOCOL_VERSION = 1
MAX_ACP_FRAME_BYTES = 1_048_576
SYNTH_ACP_AGENT_NAME = "synth-code"
SYNTH_ACP_AGENT_TITLE = "Synth Code"


class AcpErrorCode(IntEnum):
    """Standard JSON-RPC 2.0 and ACP/Synth adapter error codes."""

    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603

    NOT_INITIALIZED = -32002
    UNAUTHORIZED_ROOT = -32010
    SESSION_NOT_FOUND = -32011
    CHILD_SESSION_FORBIDDEN = -32012
    EXTENSION_NOT_NEGOTIATED = -32013
    PERMISSION_DENIED = -32014
    APPROVAL_AUTHORITY_DENIED = -32015
    APPROVAL_STALE = -32016
    CONFIG_OPTION_INVALID = -32017
    TURN_IN_FLIGHT_CONFLICT = -32018
    DELIVERY_IN_DOUBT = -32019
    UNSUPPORTED_PROTOCOL_VERSION = -32020
    FULL_REPLAY_UNAVAILABLE = -32021


class AcpMethod(StrEnum):
    """Supported ACP v1 methods, server callbacks, and negotiated Synth extensions."""

    INITIALIZE = "initialize"
    SESSION_LIST = "session/list"
    SESSION_NEW = "session/new"
    SESSION_LOAD = "session/load"
    SESSION_RESUME = "session/resume"
    SESSION_PROMPT = "session/prompt"
    SESSION_CANCEL = "session/cancel"
    SESSION_SET_CONFIG_OPTION = "session/set_config_option"

    # Server -> Client messages
    SESSION_UPDATE = "session/update"
    SESSION_REQUEST_PERMISSION = "session/request_permission"

    # Negotiated Synth extensions (root session only)
    SYNTH_ROLES_LIST = "_synth/roles/list"
    SYNTH_ROLES_SEND = "_synth/roles/send"
    SYNTH_EVIDENCE_READ = "_synth/evidence/read"


class SubagentMode(StrEnum):
    """Negotiated subagent rendering mode for this ACP peer."""

    STANDARD = "standard"
    LEGACY_META_FALLBACK = "legacy_meta_fallback"
    NONE = "none"


class PermissionAuthority(StrEnum):
    """Approval authority granted to the connected ACP host."""

    SCOPED_PREVIEW = "scoped_preview"
    NATIVE_OWNER_ONLY = "native_owner_only"


class StopReason(StrEnum):
    """Terminal ACP prompt-turn stop reasons."""

    END_TURN = "end_turn"
    CANCELLED = "cancelled"
    REFUSAL = "refusal"
    MAX_TOKENS = "max_tokens"


_SUPPORTED_SYNTH_EXTENSIONS = frozenset(
    {
        AcpMethod.SYNTH_ROLES_LIST.value,
        AcpMethod.SYNTH_ROLES_SEND.value,
        AcpMethod.SYNTH_EVIDENCE_READ.value,
    }
)


class AcpProtocolError(Exception):
    """Typed protocol, authorization, or schema refusal mapped to a JSON-RPC error."""

    def __init__(
        self,
        code: AcpErrorCode,
        error_code: str,
        message: str,
        *,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        if not isinstance(code, AcpErrorCode):
            raise TypeError("AcpProtocolError.code must be an AcpErrorCode")
        if not isinstance(error_code, str) or not error_code:
            raise ValueError("AcpProtocolError.error_code must be a non-empty string")
        if not isinstance(message, str) or not message:
            raise ValueError("AcpProtocolError.message must be a non-empty string")
        error_code = redact(error_code)[0]
        message = redact(message)[0]
        clean = redact_value(dict(data or {}))
        assert isinstance(clean, dict)
        super().__init__(f"{error_code}: {message}")
        self.code = code
        self.error_code = error_code
        self.message = message
        self.data = clean

    def to_jsonrpc_error(self) -> JsonRpcError:
        payload: dict[str, Any] = {"errorCode": self.error_code, **self.data}
        return JsonRpcError(code=int(self.code), message=self.message, data=payload)


@dataclass(frozen=True, slots=True)
class JsonRpcError:
    """Serialized JSON-RPC 2.0 error object."""

    code: int
    message: str
    data: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data:
            out["data"] = dict(self.data)
        return out


@dataclass(frozen=True, slots=True)
class JsonRpcRequest:
    """Inbound or outbound JSON-RPC 2.0 request carrying a correlation ID."""

    req_id: int | str
    method: str
    params: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class JsonRpcNotification:
    """Inbound or outbound JSON-RPC 2.0 notification (no ID)."""

    method: str
    params: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class JsonRpcResponse:
    """Inbound or outbound JSON-RPC 2.0 response correlating to a prior request ID."""

    req_id: int | str | None
    result: Any = None
    error: JsonRpcError | None = None


@dataclass(frozen=True, slots=True)
class NegotiatedExtensions:
    """Negotiated ``_synth/*`` root-session extensions."""

    roles_list: bool = False
    roles_send: bool = False
    evidence_read: bool = False

    def __post_init__(self) -> None:
        for name in ("roles_list", "roles_send", "evidence_read"):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"NegotiatedExtensions.{name} must be a bool")

    def enabled_methods(self) -> tuple[str, ...]:
        methods: list[str] = []
        if self.roles_list:
            methods.append(AcpMethod.SYNTH_ROLES_LIST.value)
        if self.roles_send:
            methods.append(AcpMethod.SYNTH_ROLES_SEND.value)
        if self.evidence_read:
            methods.append(AcpMethod.SYNTH_EVIDENCE_READ.value)
        return tuple(methods)

    def supports(self, method: AcpMethod | str) -> bool:
        value = method.value if isinstance(method, AcpMethod) else method
        if value == AcpMethod.SYNTH_ROLES_LIST.value:
            return self.roles_list
        if value == AcpMethod.SYNTH_ROLES_SEND.value:
            return self.roles_send
        if value == AcpMethod.SYNTH_EVIDENCE_READ.value:
            return self.evidence_read
        return False


def _extract_synth_meta(params: Mapping[str, Any], client_caps: Mapping[str, Any]) -> Mapping[str, Any]:
    for container in (client_caps.get("_meta"), params.get("_meta")):
        if isinstance(container, Mapping):
            synth_section = container.get("synth")
            if isinstance(synth_section, Mapping):
                return synth_section
    return {}


def _has_legacy_subagent_transcript_flag(params: Mapping[str, Any], client_caps: Mapping[str, Any]) -> bool:
    for container in (client_caps.get("_meta"), params.get("_meta")):
        if isinstance(container, Mapping) and container.get("subagent-transcript") is True:
            return True
    return False


def _parse_standard_subagents_cap(client_caps: Mapping[str, Any]) -> bool:
    raw = client_caps.get("subagents")
    if raw is True:
        return True
    if isinstance(raw, Mapping):
        supported = raw.get("supported")
        if supported is False:
            return False
        if supported is True or len(raw) == 0 or "childSessions" in raw or "events" in raw:
            return True
    return False


def _parse_requested_extensions(synth_meta: Mapping[str, Any]) -> set[str]:
    raw = synth_meta.get("extensions")
    if raw is None:
        return set()
    requested: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str):
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_PARAMS,
                    "invalid_extension_list",
                    "extensions entries must be strings",
                )
            if item in _SUPPORTED_SYNTH_EXTENSIONS:
                requested.add(item)
        return requested
    if isinstance(raw, Mapping):
        for key, enabled in raw.items():
            if not isinstance(key, str) or type(enabled) is not bool:
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_PARAMS,
                    "invalid_extension_map",
                    "extensions map must map string names to boolean flags",
                )
            if enabled and key in _SUPPORTED_SYNTH_EXTENSIONS:
                requested.add(key)
        return requested
    raise AcpProtocolError(
        AcpErrorCode.INVALID_PARAMS,
        "invalid_extensions_field",
        "client _meta.synth.extensions must be a list of strings or bool mapping",
    )


def negotiate_protocol_version(raw_version: object) -> int:
    """Validate and negotiate ACP protocol version (strictly integer >= 1)."""
    if type(raw_version) is not int:
        raise AcpProtocolError(
            AcpErrorCode.INVALID_PARAMS,
            "invalid_protocol_version",
            f"protocolVersion must be a positive integer, got {raw_version!r}",
        )
    if raw_version < ACP_PROTOCOL_VERSION:
        raise AcpProtocolError(
            AcpErrorCode.UNSUPPORTED_PROTOCOL_VERSION,
            "unsupported_protocol_version",
            f"Unsupported ACP protocolVersion {raw_version}; minimum supported is {ACP_PROTOCOL_VERSION}",
            data={"requested": raw_version, "supported": [ACP_PROTOCOL_VERSION]},
        )
    return ACP_PROTOCOL_VERSION


@dataclass(frozen=True, slots=True)
class ClientCapabilities:
    """Peer capabilities negotiated during ACP ``initialize``."""

    protocol_version: int
    subagent_mode: SubagentMode
    legacy_subagent_transcript_meta: bool
    permission_authority: PermissionAuthority
    structured_approval_preview: bool
    fs_read_text_file: bool
    fs_write_text_file: bool
    terminal: bool
    extensions: NegotiatedExtensions
    client_name: str | None = None
    client_version: str | None = None

    @classmethod
    def from_initialize_params(
        cls,
        params: Mapping[str, Any],
        *,
        server_allow_host_approvals: bool = False,
        server_extensions: NegotiatedExtensions | None = None,
    ) -> ClientCapabilities:
        if not isinstance(params, Mapping):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_initialize_params",
                "initialize params must be a JSON object",
            )
        negotiated_version = negotiate_protocol_version(params.get("protocolVersion"))

        raw_client_caps = params.get("clientCapabilities", {})
        if not isinstance(raw_client_caps, Mapping):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_client_capabilities",
                "clientCapabilities must be a JSON object",
            )
        raw_client_info = params.get("clientInfo", {})
        if raw_client_info is not None and not isinstance(raw_client_info, Mapping):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_client_info",
                "clientInfo must be a JSON object when provided",
            )
        client_info = raw_client_info or {}

        # Distinguish standard clientCapabilities.subagents from Poolside's legacy
        # _meta["subagent-transcript"] flag (SYNTH-CODE-POOL-INTERFACE-1218.md §5).
        standard_subagents = _parse_standard_subagents_cap(raw_client_caps)
        legacy_flag = _has_legacy_subagent_transcript_flag(params, raw_client_caps)
        if standard_subagents:
            subagent_mode = SubagentMode.STANDARD
        elif legacy_flag:
            subagent_mode = SubagentMode.LEGACY_META_FALLBACK
        else:
            subagent_mode = SubagentMode.NONE

        fs_caps = raw_client_caps.get("fs", {})
        if not isinstance(fs_caps, Mapping):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_fs_capabilities",
                "clientCapabilities.fs must be a JSON object",
            )

        synth_meta = _extract_synth_meta(params, raw_client_caps)
        structured_preview = synth_meta.get("structuredApprovalPreview") is True
        requested_authority = synth_meta.get("approvalAuthority")
        if (
            server_allow_host_approvals
            and structured_preview
            and requested_authority in (None, PermissionAuthority.SCOPED_PREVIEW.value)
        ):
            authority = PermissionAuthority.SCOPED_PREVIEW
        else:
            authority = PermissionAuthority.NATIVE_OWNER_ONLY

        requested_exts = _parse_requested_extensions(synth_meta)
        allowed_exts = server_extensions or NegotiatedExtensions(
            roles_list=True,
            roles_send=True,
            evidence_read=True,
        )
        negotiated_exts = NegotiatedExtensions(
            roles_list=allowed_exts.roles_list and AcpMethod.SYNTH_ROLES_LIST.value in requested_exts,
            roles_send=allowed_exts.roles_send and AcpMethod.SYNTH_ROLES_SEND.value in requested_exts,
            evidence_read=allowed_exts.evidence_read and AcpMethod.SYNTH_EVIDENCE_READ.value in requested_exts,
        )

        client_name = client_info.get("name")
        client_version = client_info.get("version")
        return cls(
            protocol_version=negotiated_version,
            subagent_mode=subagent_mode,
            legacy_subagent_transcript_meta=legacy_flag,
            permission_authority=authority,
            structured_approval_preview=structured_preview,
            fs_read_text_file=fs_caps.get("readTextFile") is True,
            fs_write_text_file=fs_caps.get("writeTextFile") is True,
            terminal=raw_client_caps.get("terminal") is True,
            extensions=negotiated_exts,
            client_name=client_name if isinstance(client_name, str) and client_name else None,
            client_version=client_version if isinstance(client_version, str) and client_version else None,
        )


@dataclass(frozen=True, slots=True)
class AgentCapabilities:
    """Capabilities advertised by the Synth Code ACP adapter during ``initialize``."""

    load_session: bool
    resume_session: bool
    list_sessions: bool
    subagents: bool
    subagent_mode: SubagentMode
    permission_authority: PermissionAuthority
    extensions: NegotiatedExtensions
    prompt_image: bool = False
    prompt_audio: bool = False
    prompt_embedded_context: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "loadSession": self.load_session,
            "resumeSession": self.resume_session,
            "listSessions": self.list_sessions,
            "sessionCapabilities": {
                **({"list": {}} if self.list_sessions else {}),
                **({"resume": {}} if self.resume_session else {}),
            },
            "subagents": self.subagents,
            "promptCapabilities": {
                "image": self.prompt_image,
                "audio": self.prompt_audio,
                "embeddedContext": self.prompt_embedded_context,
            },
            "_meta": {
                "synth": {
                    "extensions": list(self.extensions.enabled_methods()),
                    "subagentMode": self.subagent_mode.value,
                    "approvalMode": self.permission_authority.value,
                    "nativeProtocolIndependent": True,
                }
            },
        }


@dataclass(frozen=True, slots=True)
class AuthorizedRoots:
    """Fail-closed set of canonical authorized workspace roots for ACP operations."""

    roots: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.roots:
            raise ValueError("AuthorizedRoots requires at least one authorized root path")
        normalized = tuple(sorted({canonical_path(root) for root in self.roots}))
        object.__setattr__(self, "roots", normalized)

    @classmethod
    def from_paths(cls, paths: Iterable[str | Path]) -> AuthorizedRoots:
        materialized = tuple(canonical_path(p) for p in paths)
        if not materialized:
            raise AcpProtocolError(
                AcpErrorCode.UNAUTHORIZED_ROOT,
                "no_authorized_roots",
                "At least one authorized root directory must be configured",
            )
        return cls(roots=materialized)

    def is_authorized(self, candidate: str | Path) -> bool:
        try:
            resolved = canonical_path(candidate)
        except ValueError:
            return False
        return path_contained_in_any(resolved, self.roots)

    def require_authorized(self, candidate: object, *, field_name: str = "cwd") -> Path:
        if not isinstance(candidate, (str, Path)) or not str(candidate).strip() or "\0" in str(candidate):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_path",
                f"{field_name} must be a non-empty path string without NUL bytes",
                data={"field": field_name},
            )
        resolved = canonical_path(candidate)
        if not path_contained_in_any(resolved, self.roots):
            raise AcpProtocolError(
                AcpErrorCode.UNAUTHORIZED_ROOT,
                "unauthorized_root",
                f"Path {resolved!r} is outside authorized ACP roots",
                data={"field": field_name, "path": resolved},
            )
        return Path(resolved)


def _validate_request_id(raw: object) -> int | str:
    if isinstance(raw, str) and raw:
        return raw
    if type(raw) is int:
        return raw
    raise AcpProtocolError(
        AcpErrorCode.INVALID_REQUEST,
        "invalid_request_id",
        f"JSON-RPC id must be a non-empty string or integer, got {raw!r}",
    )


def parse_jsonrpc_line(
    raw: bytes | str,
    *,
    max_bytes: int = MAX_ACP_FRAME_BYTES,
) -> JsonRpcRequest | JsonRpcNotification | JsonRpcResponse:
    """Parse one NDJSON JSON-RPC 2.0 message with strict framing and schema checks."""
    if isinstance(raw, bytes):
        if len(raw) > max_bytes:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_REQUEST,
                "frame_too_large",
                f"JSON-RPC frame exceeds {max_bytes} bytes",
                data={"maxBytes": max_bytes},
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AcpProtocolError(
                AcpErrorCode.PARSE_ERROR,
                "invalid_utf8",
                f"JSON-RPC frame is not valid UTF-8: {exc}",
            ) from exc
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > max_bytes:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_REQUEST,
                "frame_too_large",
                f"JSON-RPC frame exceeds {max_bytes} bytes",
                data={"maxBytes": max_bytes},
            )
        text = raw
    else:
        raise AcpProtocolError(
            AcpErrorCode.INVALID_REQUEST,
            "invalid_frame_type",
            "JSON-RPC frame must be bytes or str",
        )

    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AcpProtocolError(
            AcpErrorCode.PARSE_ERROR,
            "json_parse_error",
            f"Malformed JSON-RPC payload: {exc.msg}",
        ) from exc

    if not isinstance(obj, dict):
        raise AcpProtocolError(
            AcpErrorCode.INVALID_REQUEST,
            "jsonrpc_not_object",
            "JSON-RPC frame must be a JSON object",
        )
    if obj.get("jsonrpc") != JSONRPC_VERSION:
        raise AcpProtocolError(
            AcpErrorCode.INVALID_REQUEST,
            "invalid_jsonrpc_version",
            f"Expected jsonrpc={JSONRPC_VERSION!r}, got {obj.get('jsonrpc')!r}",
        )

    has_method = "method" in obj
    has_id = "id" in obj
    has_result = "result" in obj
    has_error = "error" in obj

    if has_method:
        if has_result or has_error:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_REQUEST,
                "ambiguous_message",
                "JSON-RPC message cannot carry both method and result/error",
            )
        method = obj["method"]
        if not isinstance(method, str) or not method:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_REQUEST,
                "invalid_method",
                "JSON-RPC method must be a non-empty string",
            )
        params = obj.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise AcpProtocolError(
                AcpErrorCode.INVALID_PARAMS,
                "invalid_params_type",
                "ACP method params must be a JSON object",
            )
        if has_id:
            req_id = _validate_request_id(obj["id"])
            return JsonRpcRequest(req_id=req_id, method=method, params=params)
        return JsonRpcNotification(method=method, params=params)

    if has_result or has_error:
        if has_result and has_error:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_REQUEST,
                "ambiguous_response",
                "JSON-RPC response cannot contain both result and error",
            )
        if not has_id:
            raise AcpProtocolError(
                AcpErrorCode.INVALID_REQUEST,
                "missing_response_id",
                "JSON-RPC response requires an id",
            )
        resp_id = None if obj["id"] is None else _validate_request_id(obj["id"])
        if has_error:
            err = obj["error"]
            if (
                not isinstance(err, dict)
                or type(err.get("code")) is not int
                or not isinstance(err.get("message"), str)
            ):
                raise AcpProtocolError(
                    AcpErrorCode.INVALID_REQUEST,
                    "invalid_error_object",
                    "JSON-RPC error response must contain integer code and string message",
                )
            data = err.get("data")
            return JsonRpcResponse(
                req_id=resp_id,
                error=JsonRpcError(
                    code=err["code"],
                    message=err["message"],
                    data=data if isinstance(data, Mapping) else None,
                ),
            )
        return JsonRpcResponse(req_id=resp_id, result=obj["result"])

    raise AcpProtocolError(
        AcpErrorCode.INVALID_REQUEST,
        "empty_jsonrpc_message",
        "JSON-RPC object must be a request, notification, or response",
    )


def _encode_ndjson(payload: Mapping[str, Any]) -> bytes:
    encoded = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    if len(encoded) > MAX_ACP_FRAME_BYTES:
        raise AcpProtocolError(
            AcpErrorCode.INTERNAL_ERROR,
            "outbound_frame_too_large",
            f"Outbound JSON-RPC frame exceeds {MAX_ACP_FRAME_BYTES} bytes",
        )
    return encoded


def encode_jsonrpc_result(req_id: int | str, result: Any) -> bytes:
    """Serialize a JSON-RPC 2.0 success response line."""
    return _encode_ndjson({"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": result})


def encode_jsonrpc_error(req_id: int | str | None, error: JsonRpcError) -> bytes:
    """Serialize a JSON-RPC 2.0 error response line."""
    return _encode_ndjson({"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": error.to_dict()})


def encode_jsonrpc_notification(method: AcpMethod | str, params: Mapping[str, Any]) -> bytes:
    """Serialize a JSON-RPC 2.0 notification line."""
    method_name = method.value if isinstance(method, AcpMethod) else method
    return _encode_ndjson({"jsonrpc": JSONRPC_VERSION, "method": method_name, "params": dict(params)})


def encode_jsonrpc_request(
    req_id: int | str,
    method: AcpMethod | str,
    params: Mapping[str, Any],
) -> bytes:
    """Serialize a server-initiated JSON-RPC 2.0 request line."""
    method_name = method.value if isinstance(method, AcpMethod) else method
    return _encode_ndjson(
        {"jsonrpc": JSONRPC_VERSION, "id": req_id, "method": method_name, "params": dict(params)}
    )
