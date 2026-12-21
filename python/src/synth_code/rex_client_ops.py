"""Rex API 37 safe client attachment, creator-qualified calls, focus return & dynamic probes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .limits import LIMITS
from .redact import redact
from .rex_protocol import validate_unix_endpoint

__all__ = [
    "DEFAULT_UNDOABLE_CLOSE_SECS",
    "IDEMPOTENCY_KEY_MAX_BYTES",
    "IDEMPOTENT_CREATION_METHODS",
    "KNOWN_APPLE_PRIVACY_SERVICES",
    "KNOWN_APPLE_PRIVACY_STATUSES",
    "TERMINAL_BLOCK_CREATOR",
    "UNDOABLE_CLOSE_MAX_SECS",
    "UNDOABLE_CLOSE_MIN_SECS",
    "RexApiCaller",
    "RexClientError",
    "RexCreatorConflictError",
    "RexMatchExpr",
    "RexResumeTrustRule",
    "RexSchemaCapabilities",
    "call_rex_api",
    "call_terminal_method",
    "close_block_undoable",
    "default_synth_code_trust_rules",
    "disown_blocks",
    "get_apple_privacy_status",
    "inspect_server_capabilities_via_help_all",
    "make_rex_idempotency_key",
    "parse_help_all_capabilities",
    "render_rex_match_trust_rules",
    "request_block_ownership",
    "reverse_focus_history",
    "rex_match_id",
    "rex_match_name",
    "rex_match_under",
    "rex_match_uuid",
    "terminal_input",
    "terminal_write",
    "undo_last_close",
    "validate_rex_idempotency_key",
    "verify_lua_syntax",
]

RexApiCaller = Callable[[str, Mapping[str, Any] | None], Mapping[str, Any]]

IDEMPOTENT_CREATION_METHODS: frozenset[str] = frozenset(
    {
        "session.create",
        "session.new_window",
        "session.new_split",
        "session.new_layer",
        "session.new_block",
    }
)
IDEMPOTENCY_KEY_MAX_BYTES = LIMITS.rex_operation_key_bytes

TERMINAL_BLOCK_CREATOR = "com.superlogical.terminal"

UNDOABLE_CLOSE_MIN_SECS = 0
UNDOABLE_CLOSE_MAX_SECS = LIMITS.rex_close_grace_max_seconds
DEFAULT_UNDOABLE_CLOSE_SECS = LIMITS.rex_close_grace_seconds

KNOWN_APPLE_PRIVACY_SERVICES: frozenset[str] = frozenset(
    {"full_disk_access", "screen_recording", "microphone", "camera"}
)
KNOWN_APPLE_PRIVACY_STATUSES: frozenset[str] = frozenset(
    {"granted", "denied", "not_determined", "unknown"}
)

_IDEMPOTENCY_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SHORT_METHOD_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CREATOR_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?)+$")
_TRUST_RULE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_REX_STATUS_CODE_RE = re.compile(r"\(status=(\d+)(?:\s+code=([A-Za-z0-9_.-]+))?\)")
_CREATOR_CONFLICT_RE = re.compile(
    r"is for ([A-Za-z0-9_.-]+) blocks, but block (block:\S+) is a ([A-Za-z0-9_.-]+) block"
)
_TERMINAL_INPUT_KEYS: frozenset[str] = frozenset({"text", "paste", "key"})


class RexClientError(RuntimeError):
    """Structured error raised when a Rex control API call fails."""

    def __init__(
        self,
        code: str,
        stage: str,
        detail: str,
        *,
        status: int | None = None,
        method: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.status = status
        self.method = method or stage

    def payload(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "service": "rex",
            "stage": self.stage,
            "code": self.code,
            "detail": str(self),
        }
        if self.status is not None:
            result["status"] = self.status
        if self.method is not None:
            result["method"] = self.method
        return result


class RexCreatorConflictError(RexClientError):
    """Raised when a creator-qualified block call hits a block from another creator."""

    def __init__(
        self,
        *,
        creator: str,
        method: str,
        block_id: str | None = None,
        actual_creator: str | None = None,
        detail: str | None = None,
    ) -> None:
        message = detail or (
            f"Block {block_id or '<unknown>'} does not belong to creator {creator} "
            f"for {method}"
            + (f" (actual creator: {actual_creator})" if actual_creator else "")
        )
        super().__init__(
            code="conflict",
            stage=method,
            detail=message,
            status=409,
            method=method,
        )
        self.creator = creator
        self.block_id = block_id
        self.actual_creator = actual_creator


@dataclass(frozen=True, slots=True)
class RexSchemaCapabilities:
    """Dynamically discovered Rex server capabilities from ``help.all`` or ``server.version``."""

    api_revision: int
    methods: frozenset[str]
    idempotent_creation_methods: frozenset[str]
    supports_floating_layers: bool
    supports_detach_block: bool
    supports_focus_history: bool
    supports_privacy_status: bool
    supports_undo_close: bool
    block_creators: dict[str, tuple[str, ...]]
    block_flavors: dict[str, tuple[str, ...]] = field(default_factory=dict)
    source: str = "help.all"
    rex_version: str | None = None
    platform: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "api_revision": self.api_revision,
            "methods": sorted(self.methods),
            "idempotent_creation_methods": sorted(self.idempotent_creation_methods),
            "supports_floating_layers": self.supports_floating_layers,
            "supports_detach_block": self.supports_detach_block,
            "supports_focus_history": self.supports_focus_history,
            "supports_privacy_status": self.supports_privacy_status,
            "supports_undo_close": self.supports_undo_close,
            "block_creators": {
                creator: list(methods) for creator, methods in sorted(self.block_creators.items())
            },
            "block_flavors": {
                creator: list(flavors) for creator, flavors in sorted(self.block_flavors.items())
            },
            "source": self.source,
            "rex_version": self.rex_version,
            "platform": self.platform,
        }


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def _validate_prefixed_id(value: object, prefix: str, field_name: str) -> str:
    if type(value) is not str or not value.startswith(prefix):
        raise ValueError(f"{field_name} must be a {prefix}<id> string")
    suffix = value.removeprefix(prefix)
    if not suffix or any(ch.isspace() for ch in value) or _has_control_chars(value):
        raise ValueError(f"{field_name} must not be empty or contain whitespace/control chars")
    return value


def _validate_server_arg(server: str | None) -> str | None:
    if server is None:
        return None
    if type(server) is not str or not server:
        raise ValueError("server must be a non-empty string")
    if server.startswith("unix://"):
        return validate_unix_endpoint(server)
    if any(ch.isspace() for ch in server) or _has_control_chars(server):
        raise ValueError("server must not contain whitespace or control characters")
    return server


def _validate_client_arg(client: str | None) -> str | None:
    if client is None:
        return None
    if type(client) is not str or not client or any(ch.isspace() for ch in client) or _has_control_chars(client):
        raise ValueError("client must be a non-empty string without whitespace or control characters")
    return client


def _parse_rex_cli_error(method: str, returncode: int, stderr: str) -> RexClientError:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    detail = lines[-1] if lines else f"rex exited {returncode}"
    status: int | None = None
    code: str | None = None
    match = _REX_STATUS_CODE_RE.search(detail)
    if match:
        status = int(match.group(1))
        code = match.group(2)
    if not code:
        lower = detail.lower()
        if status == 409 or "conflict" in lower:
            code = "conflict"
        elif status == 403 or "forbidden" in lower:
            code = "forbidden"
        elif status == 404 or "not found" in lower:
            if "method not found" in lower or "unknown method" in lower:
                code = "method_not_found"
            elif "session" in lower:
                code = "session_not_found"
            else:
                code = "not_found"
        elif status == 400 or "bad_request" in lower:
            code = "bad_request"
        else:
            code = "rpc_failed"
    return RexClientError(code=code, stage=method, detail=detail, status=status, method=method)


def call_rex_api(
    method: str,
    params: Mapping[str, Any] | None = None,
    *,
    server: str | None = None,
    client: str | None = None,
    session: str | None = None,
    timeout: float | None = None,
    rex_bin: str = "rex",
) -> dict[str, Any]:
    """Invoke a single Rex control API method via ``rex api call`` and return its JSON dict."""
    if type(method) is not str or not method or any(ch.isspace() for ch in method) or _has_control_chars(method):
        raise ValueError("method must be a non-empty Rex API method name")
    validated_server = _validate_server_arg(server)
    validated_client = _validate_client_arg(client)
    validated_session = _validate_prefixed_id(session, "session:", "session") if session is not None else None
    effective_timeout = (
        float(LIMITS.rex_view_cli_timeout_seconds) if timeout is None else float(timeout)
    )
    if effective_timeout <= 0:
        raise ValueError("timeout must be positive")

    argv = [rex_bin, "--autostart=false"]
    if validated_server is not None:
        argv.extend(["-S", validated_server])
    if validated_client is not None:
        argv.extend(["-C", validated_client])
    argv.extend(["api", "call"])
    if validated_session is not None:
        argv.extend(["-s", validated_session])
    argv.append(method)
    if params is not None and len(params) > 0:
        argv.append(json.dumps(dict(params), separators=(",", ":")))

    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"REX_SERVER", "REX_BLOCK"}
    }
    try:
        completed = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            timeout=effective_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RexClientError(
            "timeout",
            method,
            f"Rex API call {method} timed out after {effective_timeout:g}s",
            method=method,
        ) from exc
    except OSError as exc:
        raise RexClientError(
            "rex_unavailable",
            method,
            f"Rex CLI unavailable for {method}: {exc}",
            method=method,
        ) from exc

    if completed.returncode != 0:
        raise _parse_rex_cli_error(method, completed.returncode, completed.stderr)

    raw_stdout = completed.stdout.strip()
    if not raw_stdout:
        return {}
    try:
        parsed = json.loads(raw_stdout)
    except ValueError as exc:
        raise RexClientError(
            "invalid_response",
            method,
            f"Rex API call {method} returned non-JSON output",
            method=method,
        ) from exc
    if not isinstance(parsed, dict):
        raise RexClientError(
            "invalid_response",
            method,
            f"Rex API call {method} returned a non-object JSON payload",
            method=method,
        )
    return parsed


def _invoke(
    method: str,
    params: Mapping[str, Any] | None = None,
    *,
    server: str | None = None,
    client: str | None = None,
    session: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    if caller is not None:
        reply = caller(method, dict(params) if params is not None else None)
        if not isinstance(reply, Mapping):
            raise RexClientError(
                "invalid_response",
                method,
                f"Rex API caller returned non-mapping for {method}",
                method=method,
            )
        return dict(reply)
    return call_rex_api(
        method,
        params,
        server=server,
        client=client,
        session=session,
        timeout=timeout,
    )


def _extract_api_revision(version_doc: Mapping[str, Any] | None) -> int:
    if not isinstance(version_doc, Mapping):
        return 0
    raw = version_doc.get("api_revision", 0)
    if type(raw) is int and raw >= 0:
        return raw
    return 0


def parse_help_all_capabilities(
    help_doc: Mapping[str, Any],
    *,
    version_doc: Mapping[str, Any] | None = None,
) -> RexSchemaCapabilities:
    """Parse a Rex ``help.all`` schema document into ``RexSchemaCapabilities``."""
    if not isinstance(help_doc, Mapping):
        raise TypeError("help_doc must be a mapping")

    method_names: set[str] = set()
    method_props: dict[str, set[str]] = {}
    idempotent_methods: set[str] = set()

    raw_methods = help_doc.get("methods")
    if isinstance(raw_methods, Sequence) and not isinstance(raw_methods, (str, bytes)):
        for entry in raw_methods:
            if not isinstance(entry, Mapping):
                continue
            name = entry.get("name")
            if type(name) is not str or not name:
                continue
            method_names.add(name)
            input_schema = entry.get("input_schema")
            props: set[str] = set()
            if isinstance(input_schema, Mapping):
                raw_props = input_schema.get("properties")
                if isinstance(raw_props, Mapping):
                    props = {k for k in raw_props if type(k) is str}
            method_props[name] = props
            if "idempotency_key" in props:
                idempotent_methods.add(name)

    block_creators: dict[str, tuple[str, ...]] = {}
    block_flavors: dict[str, tuple[str, ...]] = {}
    raw_block_types = help_doc.get("block_types")
    if isinstance(raw_block_types, Sequence) and not isinstance(raw_block_types, (str, bytes)):
        for entry in raw_block_types:
            if not isinstance(entry, Mapping):
                continue
            creator = entry.get("creator")
            if type(creator) is not str or not creator:
                continue
            raw_creator_methods = entry.get("methods")
            creator_methods: list[str] = []
            if isinstance(raw_creator_methods, Sequence) and not isinstance(
                raw_creator_methods, (str, bytes)
            ):
                for item in raw_creator_methods:
                    if isinstance(item, Mapping) and type(item.get("name")) is str and item["name"]:
                        creator_methods.append(item["name"])
                    elif type(item) is str and item:
                        creator_methods.append(item)
            block_creators[creator] = tuple(sorted(dict.fromkeys(creator_methods)))

            raw_flavors = entry.get("flavors")
            flavors: list[str] = []
            if isinstance(raw_flavors, Sequence) and not isinstance(raw_flavors, (str, bytes)):
                for flavor in raw_flavors:
                    if type(flavor) is str and flavor:
                        flavors.append(flavor)
            block_flavors[creator] = tuple(sorted(dict.fromkeys(flavors)))

    block_close_props = method_props.get("block.close")
    supports_undo_close = "client.undo_close" in method_names and (
        block_close_props is None or "undoable_for_secs" in block_close_props
    )

    rex_version = (
        version_doc.get("rex_version")
        if isinstance(version_doc, Mapping) and type(version_doc.get("rex_version")) is str
        else None
    )
    platform = (
        version_doc.get("platform")
        if isinstance(version_doc, Mapping) and type(version_doc.get("platform")) is str
        else None
    )

    return RexSchemaCapabilities(
        api_revision=_extract_api_revision(version_doc),
        methods=frozenset(method_names),
        idempotent_creation_methods=frozenset(idempotent_methods),
        supports_floating_layers="session.new_layer" in method_names,
        supports_detach_block="session.detach_block" in method_names,
        supports_focus_history="focus_history.reverse" in method_names,
        supports_privacy_status="server.apple.privacy_status" in method_names,
        supports_undo_close=supports_undo_close,
        block_creators=block_creators,
        block_flavors=block_flavors,
        source="help.all",
        rex_version=rex_version,
        platform=platform,
    )


def inspect_server_capabilities_via_help_all(
    *,
    server: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> RexSchemaCapabilities:
    """Discover live Rex server capabilities via ``help.all`` with ``server.version`` fallback."""
    version_doc: dict[str, Any] | None = None
    version_error: RexClientError | None = None
    try:
        version_doc = _invoke("server.version", None, server=server, caller=caller, timeout=timeout)
    except RexClientError as exc:
        version_error = exc

    try:
        help_doc = _invoke("help.all", None, server=server, caller=caller, timeout=timeout)
    except RexClientError as exc:
        if exc.code in {"method_not_found", "not_found", "unsupported"} and version_doc is not None:
            rex_version = (
                version_doc.get("rex_version")
                if type(version_doc.get("rex_version")) is str
                else None
            )
            platform = (
                version_doc.get("platform")
                if type(version_doc.get("platform")) is str
                else None
            )
            return RexSchemaCapabilities(
                api_revision=_extract_api_revision(version_doc),
                methods=frozenset(),
                idempotent_creation_methods=frozenset(),
                supports_floating_layers=False,
                supports_detach_block=False,
                supports_focus_history=False,
                supports_privacy_status=False,
                supports_undo_close=False,
                block_creators={},
                block_flavors={},
                source="server.version",
                rex_version=rex_version,
                platform=platform,
            )
        if version_error is not None:
            raise exc from version_error
        raise

    return parse_help_all_capabilities(help_doc, version_doc=version_doc)


def validate_rex_idempotency_key(key: object) -> str:
    """Validate that a Rex ``idempotency_key`` is non-empty printable ASCII <= 128 bytes."""
    if type(key) is not str or not key:
        raise ValueError("idempotency_key must be a non-empty string")
    if not key.isascii() or _has_control_chars(key) or any(ch.isspace() for ch in key):
        raise ValueError("idempotency_key must be printable ASCII without whitespace or control chars")
    if len(key.encode("ascii")) > IDEMPOTENCY_KEY_MAX_BYTES:
        raise ValueError(f"idempotency_key must be at most {IDEMPOTENCY_KEY_MAX_BYTES} bytes")
    return key


def make_rex_idempotency_key(method: str, operation_id: str, *parts: str) -> str:
    """Generate a deterministic, collision-resistant ASCII ``idempotency_key`` <= 128 bytes."""
    if type(method) is not str or method not in IDEMPOTENT_CREATION_METHODS:
        supported = ", ".join(sorted(IDEMPOTENT_CREATION_METHODS))
        raise ValueError(f"method must be one of the idempotent creation methods: {supported}")
    if type(operation_id) is not str or not operation_id.strip():
        raise ValueError("operation_id must be a non-empty string")
    for idx, part in enumerate(parts):
        if type(part) is not str:
            raise ValueError(f"idempotency key part[{idx}] must be a string")

    canonical = json.dumps(
        [method, operation_id, *parts],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    digest = hashlib.sha256(canonical).hexdigest()[:32]

    slug = _IDEMPOTENCY_SLUG_RE.sub("_", operation_id).strip("._-")
    if not slug:
        slug = "op"

    prefix = f"sc:{method}:"
    suffix = f":{digest}"
    slug_budget = IDEMPOTENCY_KEY_MAX_BYTES - len(prefix) - len(suffix)
    if slug_budget < 1:
        raise ValueError("Unable to construct idempotency key within 128-byte limit")
    trimmed_slug = slug[:slug_budget].rstrip("._-") or "op"
    key = f"{prefix}{trimmed_slug}{suffix}"
    return validate_rex_idempotency_key(key)


def request_block_ownership(
    session_id: str,
    block_ids: Sequence[str] | None = None,
    *,
    take: bool = False,
    server: str | None = None,
    client: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Claim blocks non-intrusively via ``session.own_block(mode="request")`` unless ``take=True``."""
    validated_session = _validate_prefixed_id(session_id, "session:", "session_id")
    if type(take) is not bool:
        raise ValueError("take must be a boolean")

    payload: dict[str, Any] = {
        "session_id": validated_session,
        "mode": "take" if take else "request",
    }
    if block_ids is not None:
        if isinstance(block_ids, (str, bytes)):
            raise ValueError("block_ids must be a sequence of block:<id> strings")
        validated_blocks = [
            _validate_prefixed_id(bid, "block:", "block_ids[]") for bid in block_ids
        ]
        payload["block_ids"] = validated_blocks

    reply = _invoke(
        "session.own_block",
        payload,
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )
    blocks = reply.get("blocks")
    return {"blocks": list(blocks) if isinstance(blocks, list) else []}


def disown_blocks(
    session_id: str,
    block_ids: Sequence[str] | None = None,
    *,
    server: str | None = None,
    client: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Release this client's ownership claim on blocks via ``session.disown_block``."""
    validated_session = _validate_prefixed_id(session_id, "session:", "session_id")
    payload: dict[str, Any] = {"session_id": validated_session}
    if block_ids is not None:
        if isinstance(block_ids, (str, bytes)):
            raise ValueError("block_ids must be a sequence of block:<id> strings")
        payload["block_ids"] = [
            _validate_prefixed_id(bid, "block:", "block_ids[]") for bid in block_ids
        ]

    reply = _invoke(
        "session.disown_block",
        payload,
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )
    blocks = reply.get("blocks")
    return {"blocks": list(blocks) if isinstance(blocks, list) else []}


def reverse_focus_history(
    *,
    session_id: str | None = None,
    window_id: str | None = None,
    not_session_id: str | None = None,
    not_window_id: str | None = None,
    cursor: int | None = None,
    server: str | None = None,
    client: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Step back through Rex focus history via ``focus_history.reverse``."""
    payload: dict[str, Any] = {}
    if session_id is not None:
        payload["session_id"] = _validate_prefixed_id(session_id, "session:", "session_id")
    if window_id is not None:
        payload["window_id"] = _validate_prefixed_id(window_id, "window:", "window_id")
    if not_session_id is not None:
        payload["not_session_id"] = _validate_prefixed_id(
            not_session_id, "session:", "not_session_id"
        )
    if not_window_id is not None:
        payload["not_window_id"] = _validate_prefixed_id(
            not_window_id, "window:", "not_window_id"
        )
    if cursor is not None:
        if type(cursor) is not int or cursor < 0:
            raise ValueError("cursor must be a non-negative integer")
        payload["cursor"] = cursor

    if "session_id" in payload and payload["session_id"] == payload.get("not_session_id"):
        raise ValueError("session_id and not_session_id must not be identical")
    if "window_id" in payload and payload["window_id"] == payload.get("not_window_id"):
        raise ValueError("window_id and not_window_id must not be identical")

    reply = _invoke(
        "focus_history.reverse",
        payload,
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )
    result: dict[str, Any] = {"reversed": bool(reply.get("reversed", False))}
    for key in ("session_id", "window_id", "block_id", "cursor"):
        if key in reply and reply[key] is not None:
            result[key] = reply[key]
    return result


def _qualify_block_method(method: str, creator: str) -> str:
    if type(creator) is not str or not _CREATOR_NAME_RE.fullmatch(creator):
        raise ValueError("creator must be a reverse-DNS creator name such as com.superlogical.terminal")
    if type(method) is not str or not method:
        raise ValueError("method must be a non-empty block method name")
    prefix = f"{creator}."
    if method.startswith(prefix):
        short_name = method.removeprefix(prefix)
    elif "." in method:
        raise ValueError(
            f"method {method!r} belongs to a different creator than {creator!r}"
        )
    else:
        short_name = method
    if not _SHORT_METHOD_RE.fullmatch(short_name):
        raise ValueError(f"Invalid block method name: {method!r}")
    return f"{creator}.{short_name}"


def call_terminal_method(
    session_id: str,
    block_id: str,
    method: str,
    args: Mapping[str, Any] | None = None,
    *,
    creator: str = TERMINAL_BLOCK_CREATOR,
    server: str | None = None,
    client: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Call a creator-qualified block method (``com.superlogical.terminal.<method>``).

    Invoking the creator-qualified full method name instructs Rex to enforce the block's
    creator type guard and reject blocks owned by another creator with ``conflict``
    (mapped here to ``RexCreatorConflictError``).
    """
    validated_session = _validate_prefixed_id(session_id, "session:", "session_id")
    validated_block = _validate_prefixed_id(block_id, "block:", "block_id")
    qualified_method = _qualify_block_method(method, creator)
    if args is not None and not isinstance(args, Mapping):
        raise ValueError("args must be a mapping when provided")

    payload: dict[str, Any] = {
        "session_id": validated_session,
        "block_id": validated_block,
        "args": dict(args) if args is not None else {},
    }
    try:
        return _invoke(
            qualified_method,
            payload,
            server=server,
            client=client,
            caller=caller,
            timeout=timeout,
        )
    except RexCreatorConflictError:
        raise
    except RexClientError as exc:
        if exc.code == "conflict" or exc.status == 409:
            actual_creator: str | None = None
            match = _CREATOR_CONFLICT_RE.search(str(exc))
            if match:
                actual_creator = match.group(3)
            raise RexCreatorConflictError(
                creator=creator,
                method=qualified_method,
                block_id=validated_block,
                actual_creator=actual_creator,
                detail=str(exc),
            ) from exc
        raise


def terminal_write(
    session_id: str,
    block_id: str,
    data: str,
    *,
    server: str | None = None,
    client: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Send raw terminal input via creator-qualified ``com.superlogical.terminal.write``."""
    if type(data) is not str:
        raise ValueError("data must be a string")
    return call_terminal_method(
        session_id,
        block_id,
        "write",
        {"data": data},
        creator=TERMINAL_BLOCK_CREATOR,
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )


def terminal_input(
    session_id: str,
    block_id: str,
    parts: Sequence[Mapping[str, Any]],
    *,
    server: str | None = None,
    client: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Send atomic text/paste/key input parts via ``com.superlogical.terminal.input``."""
    if isinstance(parts, (str, bytes)) or not isinstance(parts, Sequence) or len(parts) == 0:
        raise ValueError("parts must be a non-empty sequence of input part mappings")
    normalized_parts: list[dict[str, str]] = []
    for idx, part in enumerate(parts):
        if not isinstance(part, Mapping):
            raise TypeError(f"parts[{idx}] must be a mapping")
        keys = set(part.keys())
        if len(keys) != 1 or not keys.issubset(_TERMINAL_INPUT_KEYS):
            raise ValueError(
                f"parts[{idx}] must contain exactly one of: text, paste, key"
            )
        key = next(iter(keys))
        value = part[key]
        if type(value) is not str:
            raise ValueError(f"parts[{idx}][{key!r}] must be a string")
        normalized_parts.append({key: value})

    return call_terminal_method(
        session_id,
        block_id,
        "input",
        {"parts": normalized_parts},
        creator=TERMINAL_BLOCK_CREATOR,
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )


def close_block_undoable(
    session_id: str,
    block_id: str | None = None,
    *,
    window_id: str | None = None,
    undoable_for_secs: int = DEFAULT_UNDOABLE_CLOSE_SECS,
    keep_last: bool = False,
    server: str | None = None,
    client: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Close a block via ``block.close`` with bounded ``undoable_for_secs`` (0..600)."""
    validated_session = _validate_prefixed_id(session_id, "session:", "session_id")
    if (block_id is None) == (window_id is None):
        raise ValueError("Exactly one of block_id or window_id must be provided")
    if type(undoable_for_secs) is not int or not (
        UNDOABLE_CLOSE_MIN_SECS <= undoable_for_secs <= UNDOABLE_CLOSE_MAX_SECS
    ):
        raise ValueError(
            f"undoable_for_secs must be an integer between {UNDOABLE_CLOSE_MIN_SECS} and {UNDOABLE_CLOSE_MAX_SECS}"
        )
    if type(keep_last) is not bool:
        raise ValueError("keep_last must be a boolean")

    payload: dict[str, Any] = {
        "session_id": validated_session,
        "undoable_for_secs": undoable_for_secs,
    }
    if block_id is not None:
        payload["block_id"] = _validate_prefixed_id(block_id, "block:", "block_id")
    else:
        payload["window_id"] = _validate_prefixed_id(window_id, "window:", "window_id")
    if keep_last:
        payload["keep_last"] = True

    return _invoke(
        "block.close",
        payload,
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )


def undo_last_close(
    *,
    server: str | None = None,
    client: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Reopen the calling client's most recent undoable close via ``client.undo_close``."""
    return _invoke(
        "client.undo_close",
        {},
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )


def _redact_responsible_path(path: object) -> str | None:
    if type(path) is not str or not path:
        return None
    redacted, _ = redact(path)
    parts = redacted.split("/")
    if len(parts) >= 3 and parts[0] == "" and parts[1] in {"Users", "home"} and parts[2]:
        remainder = "/".join(parts[3:])
        return f"~/{remainder}" if remainder else "~"
    win_parts = redacted.split("\\")
    if (
        len(win_parts) >= 3
        and len(win_parts[0]) == 2
        and win_parts[0][1] == ":"
        and win_parts[1].lower() == "users"
        and win_parts[2]
    ):
        remainder = "\\".join(win_parts[3:])
        return f"~\\{remainder}" if remainder else "~"
    return redacted


def get_apple_privacy_status(
    *,
    server: str | None = None,
    caller: RexApiCaller | None = None,
    platform: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Inspect macOS privacy permissions via ``server.apple.privacy_status``.

    Returns a structured redacted summary dict, or ``{"supported": False, "status": "unsupported", ...}``
    on non-macOS hosts, remote connections, or older Rex servers.
    """
    if platform is not None and platform != "darwin":
        return {
            "supported": False,
            "status": "unsupported",
            "reason": "non_macos",
            "services": {},
            "responsible_path": None,
        }
    if platform is None and caller is None and sys.platform != "darwin":
        return {
            "supported": False,
            "status": "unsupported",
            "reason": "non_macos",
            "services": {},
            "responsible_path": None,
        }

    try:
        reply = _invoke(
            "server.apple.privacy_status",
            {},
            server=server,
            caller=caller,
            timeout=timeout,
        )
    except RexClientError as exc:
        if exc.code in {"method_not_found", "not_found", "unsupported"}:
            return {
                "supported": False,
                "status": "unsupported",
                "reason": exc.code,
                "services": {},
                "responsible_path": None,
            }
        if exc.code == "forbidden" or exc.status == 403:
            return {
                "supported": False,
                "status": "unsupported",
                "reason": "local_socket_required",
                "services": {},
                "responsible_path": None,
            }
        raise

    redacted_path = _redact_responsible_path(reply.get("responsible_path"))
    raw_services = reply.get("services")
    if not isinstance(raw_services, list) or len(raw_services) == 0:
        return {
            "supported": False,
            "status": "unsupported",
            "reason": "no_services_reported",
            "services": {},
            "responsible_path": redacted_path,
        }

    services: dict[str, str] = {}
    for entry in raw_services:
        if not isinstance(entry, Mapping):
            continue
        service = entry.get("service")
        status_value = entry.get("status")
        if type(service) is not str or service not in KNOWN_APPLE_PRIVACY_SERVICES:
            continue
        normalized_status = (
            status_value
            if type(status_value) is str and status_value in KNOWN_APPLE_PRIVACY_STATUSES
            else "unknown"
        )
        services[service] = normalized_status

    return {
        "supported": True,
        "status": "ok",
        "services": services,
        "responsible_path": redacted_path,
    }


def _lua_quote(value: str) -> str:
    if type(value) is not str or _has_control_chars(value):
        raise ValueError("Lua string literal must not contain control characters")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _validate_under_directory(directory: object) -> str:
    if type(directory) is not str or not directory.strip() or _has_control_chars(directory):
        raise ValueError("rex.match.under directory must be a non-empty path without control chars")
    normalized_parts = directory.replace("\\", "/").split("/")
    if ".." in normalized_parts:
        raise ValueError("rex.match.under directory must not contain '..' traversal segments")
    return directory


@dataclass(frozen=True, slots=True)
class RexMatchExpr:
    """Validated ``rex.match.*`` matcher expression for Rex Lua ``resume.trust`` rules."""

    kind: str
    argument: str | None = None

    def __post_init__(self) -> None:
        if self.kind in {"uuid", "id", "name"}:
            if self.argument is not None:
                raise ValueError(f"rex.match.{self.kind} does not accept an argument")
        elif self.kind == "under":
            _validate_under_directory(self.argument)
        else:
            raise ValueError(
                f"Unsupported rex.match kind {self.kind!r}; expected uuid, id, name, or under"
            )

    def to_lua(self) -> str:
        if self.kind == "under":
            assert self.argument is not None
            return f"rex.match.under({_lua_quote(self.argument)})"
        return f"rex.match.{self.kind}"


def rex_match_uuid() -> RexMatchExpr:
    return RexMatchExpr("uuid")


def rex_match_id() -> RexMatchExpr:
    return RexMatchExpr("id")


def rex_match_name() -> RexMatchExpr:
    return RexMatchExpr("name")


def rex_match_under(directory: str) -> RexMatchExpr:
    return RexMatchExpr("under", directory)


@dataclass(frozen=True, slots=True)
class RexResumeTrustRule:
    """Validated ``resume.trust.<name>`` rule definition."""

    name: str
    command: tuple[str | RexMatchExpr, ...]
    env: tuple[str, ...] = ()
    except_args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.name) is not str or not _TRUST_RULE_NAME_RE.fullmatch(self.name):
            raise ValueError(f"Invalid resume.trust rule name: {self.name!r}")
        if not self.command:
            raise ValueError("resume.trust rule command must not be empty")
        first = self.command[0]
        if type(first) is not str or not first or any(ch.isspace() for ch in first) or _has_control_chars(first):
            raise ValueError("resume.trust rule command[0] must be a literal executable name")
        for idx, token in enumerate(self.command):
            if isinstance(token, RexMatchExpr):
                continue
            if type(token) is not str or not token or _has_control_chars(token):
                raise ValueError(f"Invalid resume.trust command token at index {idx}")
        for var in self.env:
            if type(var) is not str or not _ENV_NAME_RE.fullmatch(var):
                raise ValueError(f"Invalid resume.trust env variable name: {var!r}")
        for item in self.except_args:
            if type(item) is not str or not item or _has_control_chars(item):
                raise ValueError(f"Invalid resume.trust except token: {item!r}")


def _coerce_trust_token(token: object) -> str | RexMatchExpr:
    if isinstance(token, RexMatchExpr):
        return token
    if type(token) is str:
        return token
    if isinstance(token, Mapping):
        kind = token.get("match")
        if type(kind) is not str:
            raise ValueError("Matcher mapping must include a string 'match' field")
        if kind == "under":
            directory = token.get("dir", token.get("directory"))
            return rex_match_under(directory)  # type: ignore[arg-type]
        return RexMatchExpr(kind)
    raise ValueError(f"Unsupported resume.trust command token: {token!r}")


def _coerce_trust_rule(rule: RexResumeTrustRule | Mapping[str, Any]) -> RexResumeTrustRule:
    if isinstance(rule, RexResumeTrustRule):
        return rule
    if not isinstance(rule, Mapping):
        raise TypeError("Each resume.trust rule must be a RexResumeTrustRule or mapping")
    name = rule.get("name")
    raw_command = rule.get("command")
    if isinstance(raw_command, (str, bytes)) or not isinstance(raw_command, Sequence):
        raise TypeError("resume.trust rule 'command' must be a sequence")
    command = tuple(_coerce_trust_token(item) for item in raw_command)
    raw_env = rule.get("env", ())
    raw_except = rule.get("except", rule.get("except_args", ()))
    if isinstance(raw_env, (str, bytes)) or not isinstance(raw_env, Sequence):
        raise TypeError("resume.trust rule 'env' must be a sequence of env var names")
    if isinstance(raw_except, (str, bytes)) or not isinstance(raw_except, Sequence):
        raise TypeError("resume.trust rule 'except' must be a sequence of strings")
    return RexResumeTrustRule(
        name=name,  # type: ignore[arg-type]
        command=command,
        env=tuple(raw_env),
        except_args=tuple(raw_except),
    )


def default_synth_code_trust_rules(
    *,
    state_dir: str = "~/.local/state/synth-code",
    binary: str = "synth-code",
) -> tuple[RexResumeTrustRule, ...]:
    """Return the default Synth Code ``resume.trust`` matcher rules."""
    state_matcher = rex_match_under(state_dir)
    return (
        RexResumeTrustRule(
            name="synth-code",
            command=(binary, "--state", state_matcher, "--run", rex_match_id(), "attach"),
        ),
        RexResumeTrustRule(
            name="synth-code-uuid",
            command=(binary, "--state", state_matcher, "--run", rex_match_uuid(), "attach"),
        ),
        RexResumeTrustRule(
            name="synth-code-name",
            command=(binary, "--state", state_matcher, "--run", rex_match_name(), "attach"),
        ),
        RexResumeTrustRule(
            name="synth-code-encoded-run",
            command=(
                binary,
                "--state",
                state_matcher,
                "--rex-run-hex",
                rex_match_id(),
                rex_match_id(),
                "attach",
            ),
        ),
    )


def verify_lua_syntax(lua_source: str, *, luac_bin: str = "luac") -> bool:
    """Validate Lua syntax with ``luac -p`` when ``luac`` is installed.

    Returns ``True`` when verified by ``luac -p``, or ``False`` when ``luac`` is not
    available on ``PATH``. Raises ``ValueError`` if ``luac -p`` reports a syntax error.
    """
    if type(lua_source) is not str:
        raise ValueError("lua_source must be a string")
    resolved = shutil.which(luac_bin)
    if resolved is None:
        return False
    completed = subprocess.run(
        [resolved, "-p", "-"],
        input=lua_source,
        text=True,
        capture_output=True,
        timeout=LIMITS.rex_operation_seconds,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or f"luac exited {completed.returncode}"
        raise ValueError(f"Generated Lua failed syntax check: {detail}")
    return True


def render_rex_match_trust_rules(
    rules: Sequence[RexResumeTrustRule | Mapping[str, Any]] | None = None,
    *,
    state_dir: str = "~/.local/state/synth-code",
    binary: str = "synth-code",
    verify_syntax: bool = True,
) -> str:
    """Render validated Rex Lua ``resume.trust`` matcher snippets using ``rex.match.*``."""
    resolved_rules = (
        default_synth_code_trust_rules(state_dir=state_dir, binary=binary)
        if rules is None
        else tuple(_coerce_trust_rule(rule) for rule in rules)
    )
    if not resolved_rules:
        raise ValueError("At least one resume.trust rule is required")

    seen_names: set[str] = set()
    blocks: list[str] = []
    for rule in resolved_rules:
        if rule.name in seen_names:
            raise ValueError(f"Duplicate resume.trust rule name: {rule.name!r}")
        seen_names.add(rule.name)

        tokens_lua = ", ".join(
            token.to_lua() if isinstance(token, RexMatchExpr) else _lua_quote(token)
            for token in rule.command
        )
        lines = [
            f'rex.set({_lua_quote(f"resume.trust.{rule.name}")}, {{',
            f"  command = {{ {tokens_lua} }},",
        ]
        if rule.except_args:
            except_lua = ", ".join(_lua_quote(item) for item in rule.except_args)
            lines.append(f"  except = {{ {except_lua} }},")
        if rule.env:
            env_lua = ", ".join(_lua_quote(item) for item in rule.env)
            lines.append(f"  env = {{ {env_lua} }},")
        lines.append("})")
        blocks.append("\n".join(lines))

    rendered = "\n\n".join(blocks) + "\n"
    if verify_syntax:
        verify_lua_syntax(rendered)
    return rendered
