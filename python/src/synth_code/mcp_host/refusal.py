"""Typed refusals of the MCP host contract (MCP_PLAN.md §8).

Every op answers `{ok: false, code, stage, cause, retryable}` on failure. `code` is a closed set;
`cause` is redacted of every secret the host holds before it leaves the process.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Mapping
from enum import StrEnum
from itertools import islice
from typing import Any, Final

from ..redact import redact as mask_secrets
from ..redact import redact_value


class Code(StrEnum):
    SERVER_UNKNOWN = "mcp_server_unknown"
    SERVER_DISABLED = "mcp_server_disabled"
    AUTH_REQUIRED = "mcp_auth_required"
    AUTH_FAILED = "mcp_auth_failed"
    SCOPE_INSUFFICIENT = "mcp_scope_insufficient"
    TOOL_UNKNOWN = "mcp_tool_unknown"
    TOOL_NOT_GRANTED = "mcp_tool_not_granted"
    TEXT_NEEDS_APPROVAL = "mcp_text_needs_approval"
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
_BEARER: Final = re.compile(r"(?i)bearer[ \t]+[A-Za-z0-9._~+/=-]+")
_BASIC: Final = re.compile(r"(?i)basic[ \t]+[A-Za-z0-9+/=-]{4,}")
_URL_USERINFO: Final = re.compile(r"(?i)((?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://)([^\s/@:]+):([^\s/@]+)@")
_SENSITIVE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bsynth_o[ar]t_v1_[A-Za-z0-9._-]{8,}\b"),
    re.compile(r"\b(?:sk_live|sk_test|sk_synth|pk_live|pk_test)_[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:sk|rk)-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|xox[baprs])_[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\blin_api_[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bdtn_[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ak|as)-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"),
    re.compile(
        r"""(?i)["']?\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|secret|token)\b["']?\s*[:=]\s*["']?[^\s,;\"'\}]+["']?"""
    ),
)
_SECRETS_LOCK = threading.Lock()
_SECRETS: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a token so `redact` strips it from any text that leaves the host."""
    if value:
        with _SECRETS_LOCK:
            _SECRETS.add(value)


def redact(text: str) -> str:
    with _SECRETS_LOCK:
        secrets_snapshot = sorted(_SECRETS, key=len, reverse=True)
    for secret in secrets_snapshot:
        text = text.replace(secret, "[redacted]")
    text = _BEARER.sub("Bearer [redacted]", text)
    text = _BASIC.sub("Basic [redacted]", text)
    if "://" in text and "@" in text:
        text = _URL_USERINFO.sub(r"\1[redacted]@", text)
    for pattern in _SENSITIVE_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return mask_secrets(text)[0]


def redact_tree(value: object) -> object:
    """Mask string leaves before JSON quoting changes their spelling."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list | tuple):
        return [redact_tree(item) for item in value]
    if isinstance(value, dict):
        return {redact(str(key)): redact_tree(item) for key, item in value.items()}
    return value


def _bounded_error(value: object, *, _depth: int = 0) -> object:
    if _depth >= 8:
        return "[truncated]"
    if isinstance(value, list):
        return [_bounded_error(item, _depth=_depth + 1) for item in value[:64]]
    if isinstance(value, Mapping):
        return {str(k): _bounded_error(v, _depth=_depth + 1) for k, v in islice(value.items(), 64)}
    return value


def redact_error_data(data: Mapping[str, Any] | None, *, bytes_max: int) -> dict[str, Any]:
    """Bound untrusted JSON-RPC error detail before recursive secret masking."""
    if not isinstance(data, Mapping):
        return {}
    cleaned = redact_tree(redact_value(_bounded_error(data)))
    if not isinstance(cleaned, dict):
        return {}
    try:
        encoded = json.dumps(cleaned, ensure_ascii=True, sort_keys=True).encode("utf-8")
    except (TypeError, ValueError):
        return {"truncated": True}
    if len(encoded) > bytes_max:
        return {"truncated": True, "bytes": len(encoded)}
    return cleaned


class McpRefusal(Exception):
    def __init__(self, code: Code, stage: Stage, cause: str, *, retryable: bool | None = None) -> None:
        self.cause = redact(cause)
        super().__init__(f"{code}: {self.cause}")
        self.code = code
        self.stage = stage
        self.retryable = code in _RETRYABLE if retryable is None else retryable

    def payload(self) -> dict[str, object]:
        return {
            "ok": False,
            "code": str(self.code),
            "stage": str(self.stage),
            "cause": self.cause,
            "retryable": self.retryable,
        }
