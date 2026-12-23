"""Read-tier ``panel_*`` MCP host proxy enforcing scoped viewer tokens (SYN-6551).

Aligns 1:1 with ``synth_glyph.studio.mcp_server`` and ``SPEC-studio.md`` §9.2:
- Proxies strictly read-tier ``panel_*`` MCP tools (``panel_list``,
  ``panel_describe_params``, ``panel_get_state``, ``panel_set_params``,
  ``panel_step``, ``panel_annotate``, ``panel_fork_rollout``,
  ``panel_play_storyboard``, ``panel_snapshot``) and ``glyph://panels`` resources
- Blocks all write-tier / run-mutating actions (``fork_from_state``,
  ``fork_trial``, ``retry_request``, ``pause_wave``, ``resume_wave``,
  ``record_pressure``) with ``write_tier_requires_view_intent``
- Blocks host filesystem/process tools (``panel_export_svg``, ``panel_reload``)
- Enforces scoped viewer tokens (constant-time digest compare, TTL, revocation,
  workspace binding, and per-token panel-ID allowlist)
- Isolates caller tokens from per-panel backend UDS tokens and guarantees zero
  token echo in any error or response payload
- Enforces request and response payload byte ceilings and ``0o600`` UDS security
"""

from __future__ import annotations

import json
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from synth_code.versioning import HOST_RELEASE
from synth_code.view_intent import (
    INTENT_ACTION_TIERS,
    ApprovalGrant,
    CustodyContext,
    IntentApprovalTier,
    ViewIntent,
    ViewIntentRefused,
    ViewIntentRouter,
)
from synth_code.visuals_registry import (
    ClientScope,
    RegistryError,
    RegistryErrorCode,
    VisualsRegistry,
    VisualStatus,
    compute_render_receipt_sha256,
    validate_panel_id,
    verify_uds_socket_security,
)

from . import view_authoring as _va

__all__ = [
    "BLOCKED_WRITE_TIER_ACTIONS",
    "MAX_PROXY_REQUEST_BYTES",
    "MAX_PROXY_RESPONSE_BYTES",
    "PROXY_MCP_RESOURCE_TEMPLATES",
    "PROXY_MCP_TOOLS",
    "READ_TIER_TOOLS",
    "GlyphHostMCPProxy",
    "uds_call_secure",
]

MAX_PROXY_REQUEST_BYTES = 65_536
MAX_PROXY_RESPONSE_BYTES = 1_048_576
_MAX_STORYBOARD_BEATS = 32
_MAX_BEAT_HOLD_MS = 5_000
_MAX_ROLLOUT_STEPS = 512
_DEFAULT_ROLLOUT_STEPS = 64
_RECV_CHUNK_BYTES = 8_192
_DEFAULT_UDS_TIMEOUT_S = 3.0

_RESOURCE_URI_RE = re.compile(r"^glyph://panels/([A-Za-z0-9][A-Za-z0-9_.-]{0,63})/(state|frame)$")
_SNAPSHOT_FORMATS = ("summary", "text", "frame_ir", "html", "png")
_STORYBOARD_FORMATS = frozenset({"summary", "text", "frame_ir"})
_STEP_MODES = (
    "delta",
    "absolute",
    "to_step",
    "to_milestone",
    "to_fork",
    "to_disagreement",
    "play",
    "pause",
    "follow",
)
_BEAT_KEYS = frozenset({"step", "active_tab", "theme", "label", "hold_ms"})
_SNAPSHOT_KEYS = frozenset({"format", "width", "height", "png_size"})
_SET_PARAMS_KEYS = frozenset({"patch", "expected_revision", "force"})
_STEP_KEYS = frozenset({"mode", "value", "expected_revision", "force"})
_ANNOTATE_KEYS = frozenset({"label", "step", "target", "kind", "clear", "expected_revision", "force"})
_FORK_ROLLOUT_KEYS = frozenset({"step", "seed", "max_steps", "actions"})
_STORYBOARD_KEYS = frozenset({"beats", "snapshot_format", "expected_revision", "force"})

READ_TIER_TOOLS: frozenset[str] = frozenset(
    {
        "panel_list",
        "panel_describe_params",
        "panel_get_state",
        "panel_set_params",
        "panel_step",
        "panel_annotate",
        "panel_fork_rollout",
        "panel_play_storyboard",
        "panel_snapshot",
    }
)
# Tools that mutate ephemeral viewer state (require ClientScope.READ_TIER, not READ_ONLY).
_INTERACTIVE_TOOLS: frozenset[str] = frozenset(
    {"panel_set_params", "panel_step", "panel_annotate", "panel_play_storyboard"}
)
BLOCKED_WRITE_TIER_ACTIONS: frozenset[str] = frozenset(
    {
        action
        for action, tier in INTENT_ACTION_TIERS.items()
        if tier in (IntentApprovalTier.MUTATE, IntentApprovalTier.PAID_SPEND)
    }
)
_BLOCKED_HOST_TOOLS: frozenset[str] = frozenset({"panel_export_svg", "panel_reload"})

PROXY_MCP_RESOURCE_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "uriTemplate": "glyph://panels/{id}/state",
        "name": "Glyph Panel State",
        "description": "Live read-tier state, monotonic revision, annotations, and focus lease.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "glyph://panels/{id}/frame",
        "name": "Glyph Panel Frame",
        "description": "Live FrameIR snapshot with deterministic render_receipt_sha256.",
        "mimeType": "application/json",
    },
)

_OPT_PID = {"type": "string", "description": "Target mounted panel identifier."}
_OPT_REV = {"type": "integer", "minimum": 0}

PROXY_MCP_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "panel_list",
        "description": "List accessible live Glyph panels bound to this scoped viewer token.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "panel_describe_params",
        "description": "List editable read-tier parameters exposed by the target panel.",
        "inputSchema": {"type": "object", "properties": {"panel_id": _OPT_PID}, "additionalProperties": False},
    },
    {
        "name": "panel_get_state",
        "description": "Read current panel state and monotonic revision.",
        "inputSchema": {"type": "object", "properties": {"panel_id": _OPT_PID}, "additionalProperties": False},
    },
    {
        "name": "panel_set_params",
        "description": "Atomically update read-tier panel parameters with optimistic concurrency.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "panel_id": _OPT_PID,
                "patch": {"type": "object"},
                "expected_revision": _OPT_REV,
                "force": {"type": "boolean"},
            },
            "required": ["patch"],
            "additionalProperties": False,
        },
    },
    {
        "name": "panel_step",
        "description": "Step panel time cursor, seek milestone/fork/disagreement, or play/pause/follow.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "panel_id": _OPT_PID,
                "mode": {"type": "string", "enum": list(_STEP_MODES)},
                "value": {},
                "expected_revision": _OPT_REV,
                "force": {"type": "boolean"},
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
    },
    {
        "name": "panel_annotate",
        "description": "Add an ephemeral read-tier pin/note/flag annotation (never mutates sealed runs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "panel_id": _OPT_PID,
                "label": {"type": "string"},
                "step": _OPT_REV,
                "target": {"type": "string"},
                "kind": {"type": "string", "enum": ["pin", "note", "flag"]},
                "clear": {"type": "boolean"},
                "expected_revision": _OPT_REV,
                "force": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "panel_fork_rollout",
        "description": "Run an ephemeral deterministic read-only simulator rollout.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "panel_id": _OPT_PID,
                "step": _OPT_REV,
                "seed": {"type": "integer"},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": _MAX_ROLLOUT_STEPS},
                "actions": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["step"],
            "additionalProperties": False,
        },
    },
    {
        "name": "panel_play_storyboard",
        "description": "Play a timed multi-beat annotated tour (auto-pauses on human input).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "panel_id": _OPT_PID,
                "beats": {"type": "array", "minItems": 1, "maxItems": _MAX_STORYBOARD_BEATS},
                "snapshot_format": {"type": "string", "enum": ["summary", "text", "frame_ir"]},
                "expected_revision": _OPT_REV,
                "force": {"type": "boolean"},
            },
            "required": ["beats"],
            "additionalProperties": False,
        },
    },
    {
        "name": "panel_snapshot",
        "description": "Capture a deterministic snapshot with render_receipt_sha256.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "panel_id": _OPT_PID,
                "format": {"type": "string", "enum": list(_SNAPSHOT_FORMATS)},
                "width": {"type": "integer", "minimum": 20, "maximum": 512},
                "height": {"type": "integer", "minimum": 6, "maximum": 256},
                "png_size": {"type": "integer", "minimum": 64, "maximum": 4096},
            },
            "additionalProperties": False,
        },
    },
)


def _scrub_secrets(value: Any, secrets_to_hide: tuple[str, ...]) -> Any:
    active = tuple(s for s in secrets_to_hide if s)
    if not active:
        return value
    if isinstance(value, str):
        out = value
        for sec in active:
            if sec in out:
                out = out.replace(sec, "[redacted]")
        return out
    if isinstance(value, Mapping):
        return {k: _scrub_secrets(v, active) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_secrets(v, active) for v in value]
    return value


def _err(code: str, detail: str | None = None, *, secrets_to_hide: tuple[str, ...] = ()) -> dict[str, Any]:
    body: dict[str, Any] = {"ok": False, "error": code, "code": code}
    if detail:
        body["detail"] = _scrub_secrets(detail, secrets_to_hide)
    return body


def uds_call_secure(
    sock_path: Path,
    method: str,
    params: Mapping[str, Any] | None = None,
    *,
    auth_token: str | None = None,
    timeout: float = _DEFAULT_UDS_TIMEOUT_S,
    max_request_bytes: int = MAX_PROXY_REQUEST_BYTES,
    max_response_bytes: int = MAX_PROXY_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Verify ``0o600`` UDS security, send one bounded JSON-lines request, return dict."""
    verify_uds_socket_security(sock_path)
    envelope: dict[str, Any] = {"method": method, "params": dict(params) if params else {}}
    if auth_token is not None:
        envelope["auth_token"] = auth_token
    try:
        payload = (json.dumps(envelope, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, "non_json_request") from exc
    if len(payload) > max_request_bytes:
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, "uds_request_too_large")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(str(sock_path))
            conn.sendall(payload)
            chunks: list[bytes] = []
            total = 0
            found_nl = False
            while total <= max_response_bytes:
                part = conn.recv(_RECV_CHUNK_BYTES)
                if not part:
                    break
                chunks.append(part)
                total += len(part)
                if b"\n" in part:
                    found_nl = True
                    break
    except OSError as exc:
        raise RegistryError(RegistryErrorCode.UDS_STAT_FAILED, f"uds_connect_failed:{exc.errno}") from exc
    line = b"".join(chunks).split(b"\n", 1)[0]
    if len(line) > max_response_bytes or (total > max_response_bytes and not found_nl):
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, "uds_response_too_large")
    if not line:
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, "uds_empty_response")
    try:
        res = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, "uds_invalid_json") from exc
    if not isinstance(res, dict):
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, "uds_response_not_object")
    return res


TransportFn = Callable[[Path, str, Mapping[str, Any] | None, str | None], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class _ValidatedCall:
    method: str
    params: dict[str, Any] | None


def _validate_tool_args(name: str, args: dict[str, Any]) -> tuple[_ValidatedCall | None, str | None]:
    if name in ("panel_describe_params", "panel_get_state"):
        if args:
            return None, f"invalid_param:{min(args)}"
        return _ValidatedCall("describe" if name == "panel_describe_params" else "get_state", None), None
    if name == "panel_set_params":
        if unk := set(args) - _SET_PARAMS_KEYS:
            return None, f"invalid_param:{min(unk)}"
        if not isinstance(args.get("patch"), dict):
            return None, "invalid_param:patch"
        if (
            "expected_revision" in args
            and args["expected_revision"] is not None
            and (type(args["expected_revision"]) is not int or args["expected_revision"] < 0)
        ):
            return None, "invalid_param:expected_revision"
        if "force" in args and type(args["force"]) is not bool:
            return None, "invalid_param:force"
        return _ValidatedCall("set_params", args), None
    if name == "panel_step":
        if unk := set(args) - _STEP_KEYS:
            return None, f"invalid_param:{min(unk)}"
        mode = args.get("mode")
        val = args.get("value")
        exp_rev = args.get("expected_revision")
        if exp_rev is not None and (type(exp_rev) is not int or exp_rev < 0):
            return None, "invalid_param:expected_revision"
        force = args.get("force", False)
        if type(force) is not bool:
            return None, "invalid_param:force"
        if mode in ("delta", "absolute", "to_step"):
            if type(val) is not int:
                return None, "step_value_must_be_int"
            if mode == "to_step" and val < 0:
                return None, "step_value_must_be_non_negative"
            patch = {"step_delta": val} if mode == "delta" else {"step": max(0, val)}
            return _ValidatedCall(
                "set_params", {"patch": patch, "expected_revision": exp_rev, "force": force}
            ), None
        if mode in ("play", "pause"):
            return _ValidatedCall(
                "set_params",
                {"patch": {"playing": mode == "play"}, "expected_revision": exp_rev, "force": force},
            ), None
        if mode == "follow":
            if val is not None and type(val) is not bool:
                return None, "follow_value_must_be_bool"
            return _ValidatedCall(
                "set_params",
                {"patch": {"follow_agent": True if val is None else val}, "expected_revision": exp_rev, "force": force},
            ), None
        if mode in ("to_milestone", "to_fork", "to_disagreement"):
            if not isinstance(val, str) or not val or "\x1b" in val or "\x00" in val:
                return None, f"step_target_must_be_string:{mode}"
            return _ValidatedCall(
                "step", {"mode": mode, "value": val, "expected_revision": exp_rev, "force": force}
            ), None
        return None, f"invalid_step_mode:{mode!r}"
    if name == "panel_annotate":
        if unk := set(args) - _ANNOTATE_KEYS:
            return None, f"invalid_param:{min(unk)}"
        clear = args.get("clear", False)
        if type(clear) is not bool:
            return None, "invalid_param:clear"
        label = args.get("label")
        if not clear and (not isinstance(label, str) or not label or "\x1b" in label or "\x00" in label):
            return None, "invalid_param:label"
        kind = args.get("kind", "pin")
        if kind not in ("pin", "note", "flag"):
            return None, f"invalid_param:kind:{kind!r}"
        return _ValidatedCall("annotate", args), None
    if name == "panel_fork_rollout":
        if unk := set(args) - _FORK_ROLLOUT_KEYS:
            return None, f"invalid_param:{min(unk)}"
        if type(args.get("step")) is not int or args["step"] < 0:
            return None, "invalid_param:step"
        ms = args.get("max_steps", _DEFAULT_ROLLOUT_STEPS)
        if type(ms) is not int or ms < 1 or ms > _MAX_ROLLOUT_STEPS:
            return None, "invalid_param:max_steps"
        if "seed" in args and type(args["seed"]) is not int:
            return None, "invalid_param:seed"
        if "actions" in args:
            acts = args["actions"]
            if not isinstance(acts, list) or not all(isinstance(x, str) and "\x00" not in x for x in acts):
                return None, "invalid_param:actions"
        return _ValidatedCall("fork_rollout", args), None
    if name == "panel_play_storyboard":
        if unk := set(args) - _STORYBOARD_KEYS:
            return None, f"invalid_param:{min(unk)}"
        beats = args.get("beats")
        if not isinstance(beats, list) or len(beats) < 1 or len(beats) > _MAX_STORYBOARD_BEATS:
            return None, "invalid_param:beats"
        for idx, beat in enumerate(beats):
            if not isinstance(beat, dict) or (set(beat) - _BEAT_KEYS):
                return None, f"invalid_param:beats[{idx}]"
            if "hold_ms" in beat and (
                type(beat["hold_ms"]) is not int or beat["hold_ms"] < 0 or beat["hold_ms"] > _MAX_BEAT_HOLD_MS
            ):
                return None, f"invalid_param:beats[{idx}].hold_ms"
            if "label" in beat and (not isinstance(beat["label"], str) or "\x1b" in beat["label"] or "\x00" in beat["label"]):
                return None, f"invalid_param:beats[{idx}].label"
        sfmt = args.get("snapshot_format", "summary")
        if sfmt not in _STORYBOARD_FORMATS:
            return None, f"invalid_snapshot_format:{sfmt!r}"
        return _ValidatedCall("play_storyboard", args), None
    if name == "panel_snapshot":
        if unk := set(args) - _SNAPSHOT_KEYS:
            return None, f"invalid_param:{min(unk)}"
        fmt = args.get("format", "summary")
        if fmt not in _SNAPSHOT_FORMATS:
            return None, f"invalid_snapshot_format:{fmt!r}"
        return _ValidatedCall("snapshot", args if args else None), None
    return None, "unknown_tool"


class GlyphHostMCPProxy:
    """Scoped read-tier MCP proxy bridging agent tool calls to mounted ``0o600`` panel sockets."""

    def __init__(
        self,
        registry: VisualsRegistry,
        *,
        allowed_panel_ids: frozenset[str] | set[str] | tuple[str, ...] | None = None,
        backend_panel_tokens: Mapping[str, str] | None = None,
        max_request_bytes: int = MAX_PROXY_REQUEST_BYTES,
        max_response_bytes: int = MAX_PROXY_RESPONSE_BYTES,
        transport: TransportFn | None = None,
        intent_router: ViewIntentRouter | None = None,
        server_name: str = "synth-code-glyph-proxy",
        version: str = HOST_RELEASE,
    ) -> None:
        if type(max_request_bytes) is not int or max_request_bytes < 1 or max_request_bytes > MAX_PROXY_REQUEST_BYTES:
            raise ValueError("invalid max_request_bytes")
        if type(max_response_bytes) is not int or max_response_bytes < 1 or max_response_bytes > MAX_PROXY_RESPONSE_BYTES:
            raise ValueError("invalid max_response_bytes")
        self.registry = registry
        self._allowed_panel_ids = (
            frozenset(validate_panel_id(p) for p in allowed_panel_ids)
            if allowed_panel_ids is not None
            else None
        )
        self._backend_tokens = dict(backend_panel_tokens) if backend_panel_tokens else {}
        self.max_request_bytes = max_request_bytes
        self.max_response_bytes = max_response_bytes
        self._transport = transport
        self._intent_router = ViewIntentRouter() if intent_router is None else intent_router
        self.server_name = server_name
        self.version = version

    def _forward(
        self,
        panel_id: str,
        sock_path: Path,
        method: str,
        params: Mapping[str, Any] | None,
        *,
        caller_token: str,
    ) -> dict[str, Any]:
        backend_tok = self._backend_tokens.get(panel_id)
        hide = (caller_token, backend_tok or "")
        try:
            if self._transport is not None:
                verify_uds_socket_security(sock_path)
                res = self._transport(sock_path, method, params, backend_tok)
            else:
                res = uds_call_secure(
                    sock_path,
                    method,
                    params,
                    auth_token=backend_tok,
                    max_request_bytes=self.max_request_bytes,
                    max_response_bytes=self.max_response_bytes,
                )
        except RegistryError as exc:
            return _err(exc.code.value, secrets_to_hide=hide)
        if not isinstance(res, dict):
            return _err("uds_response_not_object", secrets_to_hide=hide)
        try:
            encoded = json.dumps(res, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            return _err("uds_invalid_json", secrets_to_hide=hide)
        if len(encoded) > self.max_response_bytes:
            return _err("uds_response_too_large", secrets_to_hide=hide)
        return _scrub_secrets(res, hide)

    def _visible_panels(self, *, workspace_id: str, token_panels: frozenset[str]) -> list[str]:
        candidates = set(token_panels)
        if self._allowed_panel_ids is not None:
            candidates &= self._allowed_panel_ids
        visible: list[str] = []
        for entry in self.registry.list_visuals(workspace_id=workspace_id):
            if entry.visual_id in candidates and entry.status is VisualStatus.LIVE and entry.socket_path:
                visible.append(entry.visual_id)
        return sorted(visible)

    def call_tool(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        *,
        auth_token: Any,
        workspace_id: str,
        now_ns: int | None = None,
    ) -> dict[str, Any]:
        """Authorize, validate byte limits & read-tier allowlist, and forward one ``panel_*`` call."""
        caller_str = auth_token if isinstance(auth_token, str) else ""
        hide = (caller_str,)
        if not isinstance(name, str) or not name:
            return _err("unknown_tool", secrets_to_hide=hide)
        normalized_action = name.removeprefix("panel_")
        if name in BLOCKED_WRITE_TIER_ACTIONS or normalized_action in BLOCKED_WRITE_TIER_ACTIONS:
            return _err("write_tier_requires_view_intent", name, secrets_to_hide=hide)
        if name in _BLOCKED_HOST_TOOLS:
            return _err("tool_not_allowed_in_read_tier_proxy", name, secrets_to_hide=hide)
        if name not in READ_TIER_TOOLS:
            return _err("unknown_tool", secrets_to_hide=hide)

        if args is not None and not isinstance(args, Mapping):
            return _err("tool_args_must_be_object", secrets_to_hide=hide)
        clean_args = dict(args) if args else {}
        try:
            req_bytes = json.dumps(clean_args, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            return _err("invalid_json_arguments", secrets_to_hide=hide)
        if len(req_bytes) > self.max_request_bytes:
            return _err("request_too_large", secrets_to_hide=hide)

        if name == "panel_list":
            if clean_args:
                return _err(f"invalid_param:{min(clean_args)}", secrets_to_hide=hide)
            try:
                grant = self.registry.tokens.authenticate(
                    auth_token, workspace_id=workspace_id, now_ns=now_ns
                )
            except RegistryError as exc:
                return _err(exc.code.value, secrets_to_hide=hide)
            panel_ids = self._visible_panels(
                workspace_id=workspace_id, token_panels=grant.allowed_panel_ids
            )
            entries = [
                {
                    "id": pid,
                    "status": "live",
                    "state_uri": f"glyph://panels/{pid}/state",
                    "frame_uri": f"glyph://panels/{pid}/frame",
                }
                for pid in panel_ids
            ]
            return {"ok": True, "panels": entries, "count": len(entries)}

        raw_pid = clean_args.pop("panel_id", None)
        try:
            if raw_pid is None:
                grant = self.registry.tokens.authenticate(
                    auth_token, workspace_id=workspace_id, now_ns=now_ns
                )
                visible = self._visible_panels(
                    workspace_id=workspace_id, token_panels=grant.allowed_panel_ids
                )
                if len(visible) != 1:
                    return _err("panel_id_required", secrets_to_hide=hide)
                panel_id = visible[0]
            else:
                panel_id = validate_panel_id(raw_pid)
                grant = self.registry.tokens.authenticate(
                    auth_token, workspace_id=workspace_id, panel_id=panel_id, now_ns=now_ns
                )
        except RegistryError as exc:
            return _err(exc.code.value, secrets_to_hide=hide)

        if self._allowed_panel_ids is not None and panel_id not in self._allowed_panel_ids:
            return _err("unauthorized_panel", panel_id, secrets_to_hide=hide)
        if name in _INTERACTIVE_TOOLS and grant.scope is ClientScope.READ_ONLY:
            return _err(RegistryErrorCode.CLIENT_SCOPE_READ_ONLY.value, name, secrets_to_hide=hide)

        try:
            entry = self.registry.get(panel_id, workspace_id=workspace_id)
        except RegistryError as exc:
            return _err(exc.code.value, secrets_to_hide=hide)
        if entry.status is not VisualStatus.LIVE or entry.socket_path is None:
            return _err("panel_not_live", panel_id, secrets_to_hide=hide)

        validated, arg_err = _validate_tool_args(name, clean_args)
        if arg_err is not None or validated is None:
            return _err(arg_err or "invalid_param", secrets_to_hide=hide)

        res = self._forward(
            panel_id,
            Path(entry.socket_path),
            validated.method,
            validated.params,
            caller_token=caller_str,
        )
        if name == "panel_snapshot" and res.get("ok") and "render_receipt_sha256" not in res:
            res = {
                **res,
                "panel_id": panel_id,
                "format": clean_args.get("format", "summary"),
                "render_receipt_sha256": compute_render_receipt_sha256(res),
            }
        return res

    def submit_view_intent(
        self,
        raw_intent: ViewIntent | Mapping[str, Any],
        context: CustodyContext,
        *,
        panel_id: str,
        run_id: str,
        approval: ApprovalGrant | None = None,
        source_workspace_id: str | None = None,
        now_ns: int | None = None,
    ) -> dict[str, Any]:
        """Route a hosted ``ViewIntent`` through ``ViewIntentRouter`` with journal event envelopes."""
        try:
            pid = validate_panel_id(panel_id)
            intent = raw_intent if isinstance(raw_intent, ViewIntent) else ViewIntent.from_dict(raw_intent)
        except (RegistryError, ViewIntentRefused) as exc:
            return _err(exc.code.value, exc.detail)
        if not isinstance(run_id, str) or not run_id.strip():
            return _err("invalid_field", "run_id")
        ap_digest = None if approval is None else approval.approval_digest
        received = _va.build_view_intent_custody_record(intent, panel_id=pid, run_id=run_id, approval_digest=ap_digest)
        try:
            receipt = self._intent_router.route(
                intent, context, approval=approval, source_workspace_id=source_workspace_id, now_ns=now_ns
            )
        except ViewIntentRefused as exc:
            resolved = _va.build_view_intent_custody_resolution(intent, panel_id=pid, run_id=run_id, refusal=exc)
            return {**exc.to_dict(), "events": [received, resolved]}
        resolved = _va.build_view_intent_custody_resolution(intent, panel_id=pid, run_id=run_id, receipt=receipt)
        return {"ok": True, "replayed": receipt.replayed, "receipt": receipt.to_dict(), "events": [received, resolved]}

    def read_resource(
        self,
        uri: str,
        *,
        auth_token: Any,
        workspace_id: str,
        now_ns: int | None = None,
    ) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
        caller_str = auth_token if isinstance(auth_token, str) else ""
        if not isinstance(uri, str) or not uri or "\x1b" in uri or "\x00" in uri:
            return None, (-32602, "invalid_resource_uri")
        if uri == "glyph://panels":
            body = self.call_tool("panel_list", {}, auth_token=auth_token, workspace_id=workspace_id, now_ns=now_ns)
            if not body.get("ok"):
                return None, (-32001, str(body.get("error", "unauthorized_client")))
            return _resource_json(uri, body), None
        match = _RESOURCE_URI_RE.fullmatch(uri)
        if match is None:
            return None, (-32602, "invalid_resource_uri")
        panel_id, sub = match.group(1), match.group(2)
        tool = "panel_get_state" if sub == "state" else "panel_snapshot"
        targs: dict[str, Any] = {"panel_id": panel_id}
        if sub == "frame":
            targs["format"] = "frame_ir"
        res = self.call_tool(tool, targs, auth_token=auth_token, workspace_id=workspace_id, now_ns=now_ns)
        if not res.get("ok"):
            err_code = _scrub_secrets(str(res.get("error", "resource_read_failed")), (caller_str,))
            return None, (-32002 if "unauthorized" in err_code else -32000, err_code)
        return _resource_json(uri, {"panel_id": panel_id, **res}), None

    def handle_jsonrpc(
        self,
        msg: Mapping[str, Any],
        *,
        auth_token: Any,
        workspace_id: str,
        now_ns: int | None = None,
    ) -> dict[str, Any] | None:
        """Handle one JSON-RPC 2.0 MCP envelope scoped to ``auth_token`` and ``workspace_id``."""
        method = msg.get("method")
        req_id = msg.get("id")
        if req_id is None:
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": self.server_name, "version": self.version},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list(PROXY_MCP_TOOLS)}}
        if method == "resources/templates/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"resourceTemplates": list(PROXY_MCP_RESOURCE_TEMPLATES)},
            }
        if method == "resources/list":
            try:
                grant = self.registry.tokens.authenticate(
                    auth_token, workspace_id=workspace_id, now_ns=now_ns
                )
            except RegistryError as exc:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": exc.code.value}}
            resources: list[dict[str, Any]] = [
                {"uri": "glyph://panels", "name": "Live Glyph Panels", "mimeType": "application/json"}
            ]
            for pid in self._visible_panels(workspace_id=workspace_id, token_panels=grant.allowed_panel_ids):
                resources.append({"uri": f"glyph://panels/{pid}/state", "name": f"Panel {pid} state", "mimeType": "application/json"})
                resources.append({"uri": f"glyph://panels/{pid}/frame", "name": f"Panel {pid} frame", "mimeType": "application/json"})
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}}
        if method == "resources/read":
            p = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
            uri = p.get("uri")
            res, err = self.read_resource(
                uri if isinstance(uri, str) else "",
                auth_token=auth_token,
                workspace_id=workspace_id,
                now_ns=now_ns,
            )
            if err is not None:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": err[0], "message": err[1]}}
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        if method == "tools/call":
            p = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
            tname = p.get("name", "")
            targs = p.get("arguments")
            if targs is None:
                targs = {}
            elif not isinstance(targs, Mapping):
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "tool_arguments_must_be_object"}}
            out = self.call_tool(
                tname if isinstance(tname, str) else "",
                targs,
                auth_token=auth_token,
                workspace_id=workspace_id,
                now_ns=now_ns,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(out, separators=(",", ":"))}],
                    "isError": not bool(out.get("ok", False)),
                },
            }
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown_method"}}


def _resource_json(uri: str, body: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(body, sort_keys=True, separators=(",", ":")),
            }
        ]
    }
