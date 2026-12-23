"""Optional ACP v1 stdio adapter for exposing authorized Synth Code sessions (SUB-603).

Provides ``run_acp_stdio(argv)`` for ``synth-code acp`` dispatch, JSON-RPC 2.0 framing,
strict capability negotiation (distinguishing standard ``clientCapabilities.subagents``
from Poolside's legacy ``_meta["subagent-transcript"]`` fallback), full-transcript
replay paging, reliable ``InputTracker`` prompt deduplication, foreground-only cancel,
``ApprovalCoordinator`` permission bridging, and opted-in ``_synth/*`` extensions.
"""

from __future__ import annotations

from .approvals_bridge import AcpApprovalBridge, PendingPermissionRecord
from .extensions import (
    ACP_EXTENSION_PACKAGE_ID,
    ACP_EXTENSION_PACKAGE_REVISION,
    ChildSessionRecord,
    EvidenceArtifact,
    InterAgentMessage,
    RoleDescriptor,
    SubagentProjector,
    SynthExtensionHandler,
    make_child_session_id,
)
from .protocol import (
    ACP_PROTOCOL_VERSION,
    JSONRPC_VERSION,
    MAX_ACP_FRAME_BYTES,
    SYNTH_ACP_AGENT_NAME,
    SYNTH_ACP_AGENT_TITLE,
    AcpErrorCode,
    AcpMethod,
    AcpProtocolError,
    AgentCapabilities,
    AuthorizedRoots,
    ClientCapabilities,
    JsonRpcError,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcResponse,
    NegotiatedExtensions,
    PermissionAuthority,
    StopReason,
    SubagentMode,
    encode_jsonrpc_error,
    encode_jsonrpc_notification,
    encode_jsonrpc_request,
    encode_jsonrpc_result,
    negotiate_protocol_version,
    parse_jsonrpc_line,
)
from .server import (
    DEFAULT_MAX_WORKERS,
    AcpStdioServer,
    run_acp_stdio,
)
from .session_bridge import (
    MAX_REPLAY_PAGES,
    AcpSessionBridge,
    AcpSessionRuntime,
    ConfigOption,
    ConfigOptionValue,
    HistoryPage,
)
from .workspace_runtime import WORKSPACE_EXTENSIONS, WorkspaceAcpRuntime

__all__ = [
    "ACP_EXTENSION_PACKAGE_ID",
    "ACP_EXTENSION_PACKAGE_REVISION",
    "ACP_PROTOCOL_VERSION",
    "DEFAULT_MAX_WORKERS",
    "JSONRPC_VERSION",
    "MAX_ACP_FRAME_BYTES",
    "MAX_REPLAY_PAGES",
    "SYNTH_ACP_AGENT_NAME",
    "SYNTH_ACP_AGENT_TITLE",
    "WORKSPACE_EXTENSIONS",
    "AcpApprovalBridge",
    "AcpErrorCode",
    "AcpMethod",
    "AcpProtocolError",
    "AcpSessionBridge",
    "AcpSessionRuntime",
    "AcpStdioServer",
    "AgentCapabilities",
    "AuthorizedRoots",
    "ChildSessionRecord",
    "ClientCapabilities",
    "ConfigOption",
    "ConfigOptionValue",
    "EvidenceArtifact",
    "HistoryPage",
    "InterAgentMessage",
    "JsonRpcError",
    "JsonRpcNotification",
    "JsonRpcRequest",
    "JsonRpcResponse",
    "NegotiatedExtensions",
    "PendingPermissionRecord",
    "PermissionAuthority",
    "RoleDescriptor",
    "StopReason",
    "SubagentMode",
    "SubagentProjector",
    "SynthExtensionHandler",
    "WorkspaceAcpRuntime",
    "encode_jsonrpc_error",
    "encode_jsonrpc_notification",
    "encode_jsonrpc_request",
    "encode_jsonrpc_result",
    "make_child_session_id",
    "negotiate_protocol_version",
    "parse_jsonrpc_line",
    "run_acp_stdio",
]
