"""Typed refusals of the MCP host contract (MCP_PLAN.md §8).

Every op answers `{ok: false, code, stage, cause, retryable}` on failure. `code` is a closed set;
`cause` is redacted of every secret the host holds before it leaves the process.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Final


class Code(StrEnum):
    SERVER_UNKNOWN = "mcp_server_unknown"
    SERVER_DISABLED = "mcp_server_disabled"
    AUTH_REQUIRED = "mcp_auth_required"
    AUTH_FAILED = "mcp_auth_failed"
    SCOPE_INSUFFICIENT = "mcp_scope_insufficient"
    TOOL_UNKNOWN = "mcp_tool_unknown"
    TOOL_NOT_GRANTED = "mcp_tool_not_granted"
    CATALOG_DRIFT = "mcp_catalog_drift"
    ARGUMENTS_INVALID = "mcp_arguments_invalid"
    TIMEOUT = "mcp_timeout"
    TRANSPORT_FAILED = "mcp_transport_failed"
    RESULT_TOO_LARGE = "mcp_result_too_large"
    CALL_IN_DOUBT = "mcp_call_in_doubt"
    WORKSPACE_UNTRUSTED = "mcp_workspace_untrusted"
    CALLER_UNNAMED = "mcp_caller_unnamed"
    WORKSPACE_CONFIG_REFUSED = "mcp_workspace_config_refused"
    # lane:mcprun: the `run` op (read-only code mode)
    RUN_TIMEOUT = "mcp_run_timeout"
    RUN_CALL_LIMIT = "mcp_run_call_limit"
    RUN_WRITE_REFUSED = "mcp_run_write_refused"
    RUN_SCRIPT_ERROR = "mcp_run_script_error"


class Stage(StrEnum):
    REQUEST = "request"
    REGISTRY = "registry"
    GRANT = "grant"
    AUTH = "auth"
    CONNECT = "connect"
    CATALOG = "catalog"
    VALIDATE = "validate"
    CALL = "call"
    RESULT = "result"
    RUN = "run"  # lane:mcprun


_RETRYABLE: Final = frozenset({Code.TIMEOUT, Code.TRANSPORT_FAILED})
_BEARER: Final = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+")
_SECRETS: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a token so `redact` strips it from any text that leaves the host."""
    if value:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return _BEARER.sub("Bearer [redacted]", text)


class McpRefusal(Exception):
    def __init__(self, code: Code, stage: Stage, cause: str, *, retryable: bool | None = None) -> None:
        super().__init__(f"{code}: {cause}")
        self.code = code
        self.stage = stage
        self.cause = redact(cause)
        self.retryable = code in _RETRYABLE if retryable is None else retryable

    def payload(self) -> dict[str, object]:
        return {
            "ok": False,
            "code": str(self.code),
            "stage": str(self.stage),
            "cause": self.cause,
            "retryable": self.retryable,
        }
