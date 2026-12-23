"""Standalone Visuals Registry, scoped viewer tokens, ``cursor.command`` bridge,
and strict ``dir_fd`` + ``O_NOFOLLOW`` ``.glyph/`` config discovery (SYN-6551).

Matches ``synth_glyph`` ``origin/dev@a52f6742`` 1:1 while remaining import-safe
with bundled ``synth-glyph==0.0.2``.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import time
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .view_intent import _has_unsafe_chars

__all__ = [
    "CURSOR_COMMAND_SCHEMA", "MAX_MCP_PANELS", "MAX_TOML_BYTES", "MAX_UDS_PATH_BYTES",
    "VISUAL_ENTRY_SCHEMA", "VISUAL_REGISTRY_SCHEMA", "ClientScope", "ConfigAsset",
    "ConfigLayer", "CursorCommand", "CursorCommandKind", "HostedConfigDiscovery",
    "RegistryError", "RegistryErrorCode", "RegistryFilter", "SenderRole", "ViewerGrant",
    "ViewerTokenStore", "VisualEntry", "VisualKind", "VisualReopenReceipt", "VisualStatus",
    "VisualsRegistry", "compute_render_receipt_sha256", "discover_glyph_config_dir",
    "discover_panel_sockets", "resolve_hosted_config_layers", "validate_panel_id",
    "verify_uds_socket_security",
]

_b = MappingProxyType({
    "uds_path_max": 103, "mcp_panels_max": 64, "entries_max": 1_024, "recent_max": 32,
    "toml_max": 262_144, "cfg_files_max": 128, "reg_bytes_max": 4_194_304,
    "slug_max": 128, "title_max": 256, "label_max": 256, "filter_max": 512, "tags_max": 16,
    "tok_bytes": 32, "tok_ttl_ns": 3_600_000_000_000,
    "uds_mode": 0o600, "file_mode": 0o600, "world_w": 0o002,
    "ascii_min": 32, "ascii_del": 127,
    "bidi_lre": 0x202A, "bidi_rlo": 0x202E, "bidi_lri": 0x2066, "bidi_pdi": 0x2069,
})

VISUAL_ENTRY_SCHEMA = "synth.glyph-visual-entry.v1"
VISUAL_REGISTRY_SCHEMA = "synth.glyph-visual-registry.v1"
CURSOR_COMMAND_SCHEMA = "synth.glyph-cursor-command.v1"
MAX_UDS_PATH_BYTES: int = _b["uds_path_max"]
MAX_MCP_PANELS: int = _b["mcp_panels_max"]
MAX_TOML_BYTES: int = _b["toml_max"]

_PANEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ANNOTATION_KINDS = frozenset({"pin", "note", "flag"})
_VIEWPORT_MODES = frozenset({"tactical", "minimap", "raster", "wall_5x2"})
_ANNOTATION_SEVERITIES = frozenset({"info", "warn", "error", "ok"})
_CURSOR_CMD_KEYS = frozenset({
    "schema", "command_id", "panel_id", "workspace_id", "sender_role",
    "command", "params", "expected_revision", "emitted_at_ns",
})
_CURSOR_CMD_OPT = frozenset({"expected_revision"})
_ENTRY_KEYS = frozenset({
    "schema", "visual_id", "title", "kind", "status", "workspace_id", "run_id",
    "source_id", "view_id", "revision", "origin_conversation_id",
    "render_receipt_sha256", "source_sha256", "socket_path",
    "created_at_ns", "last_opened_at_ns", "link_group", "tags", "origin_run_started_sha256",
})
_ENTRY_OPT = frozenset({"origin_run_started_sha256"})

class ClientScope(StrEnum):
    READ_ONLY = "read_only"
    READ_TIER = "read_tier"

class ConfigLayer(StrEnum):
    BUILTIN = "builtin"
    USER = "user"
    PROJECT = "project"
    RUN_SIDECAR = "run_sidecar"
    CLI = "cli"

class VisualKind(StrEnum):
    RUN = "run"
    BRIEF = "brief"
    CHART = "chart"
    TRACE = "trace"
    PANEL = "panel"

class VisualStatus(StrEnum):
    LIVE = "live"
    SEALED = "sealed"
    TEMPLATE = "template"
    CLOSED = "closed"

class RegistryFilter(StrEnum):
    ALL = "all"
    RECENT = "recent"
    LIVE = "live"
    SEALED = "sealed"
    TEMPLATE = "template"

class CursorCommandKind(StrEnum):
    """Reverse agent -> pane narration commands matching ``glyph@a52f6742``."""

    SET_TRIAL = "set_trial"
    SET_STEP = "set_step"
    SET_FILTER = "set_filter"
    ADD_ANNOTATION = "add_annotation"
    SWITCH_MODE = "switch_mode"
    SET_MILESTONE = "set_milestone"
    SET_GHOST = "set_ghost"
    SET_SALIENCY = "set_saliency"
    SET_FAILURE_REASON = "set_failure_reason"
    SET_CALL_ID = "set_call_id"
    CLEAR_FILTERS = "clear_filters"

class SenderRole(StrEnum):
    CORE = "core"
    TEMPER = "temper"
    ADVISOR = "advisor"
    VISUALIZER = "visualizer"
    MANAGER = "manager"
    SUBAGENT = "subagent"

class RegistryErrorCode(StrEnum):
    INVALID_PANEL_ID = "invalid_panel_id"
    INVALID_FIELD = "invalid_field"
    UNKNOWN_FIELDS = "unknown_fields"
    MISSING_FIELDS = "missing_fields"
    INVALID_SCHEMA = "invalid_schema"
    VISUAL_NOT_FOUND = "visual_not_found"
    VISUAL_ALREADY_EXISTS = "visual_already_exists"
    REGISTRY_FULL = "registry_capacity_exceeded"
    RENDER_RECEIPT_MISMATCH = "render_receipt_mismatch"
    RENDER_RECEIPT_REQUIRED = "render_receipt_required"
    UDS_PATH_TOO_LONG = "uds_path_too_long"
    UDS_MISSING = "uds_socket_missing"
    UDS_STAT_FAILED = "uds_stat_failed"
    UDS_SYMLINK = "uds_symlink_forbidden"
    UDS_NOT_SOCKET = "uds_not_a_socket"
    UDS_INSECURE_MODE = "uds_insecure_permissions"
    UDS_FOREIGN_UID = "uds_foreign_owner_uid"
    TOO_MANY_PANELS = "too_many_panels"
    PANEL_DIR_MISSING = "panel_sock_dir_missing"
    UNAUTHORIZED_CLIENT = "unauthorized_client"
    TOKEN_REVOKED = "token_revoked"
    TOKEN_EXPIRED = "token_expired"
    FOREIGN_WORKSPACE = "foreign_workspace"
    UNAUTHORIZED_PANEL = "unauthorized_panel"
    CLIENT_SCOPE_READ_ONLY = "client_scope_read_only"
    CONFIG_MISSING = "config_dir_missing"
    CONFIG_SYMLINK = "config_symlink_rejected"
    CONFIG_TRAVERSAL = "config_path_traversal"
    CONFIG_WORLD_WRITABLE = "config_world_writable"
    CONFIG_FOREIGN_UID = "config_foreign_owner_uid"
    CONFIG_NOT_REGULAR = "config_not_regular_file"
    CONFIG_NOT_DIR = "config_not_directory"
    CONFIG_TOO_LARGE = "config_file_too_large"
    CONFIG_TOO_MANY = "config_too_many_files"
    CONFIG_INVALID_TOML = "config_invalid_toml"
    CONFIG_READ_ERROR = "config_read_error"

class RegistryError(ValueError):
    """Typed fail-closed error for visuals registry, tokens, UDS, and config."""

    def __init__(self, code: RegistryErrorCode, detail: str = "") -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code.value}:{detail}" if detail else code.value)

def _req_clean(value: Any, name: str, *, max_len: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()) or len(value) > max_len or _has_unsafe_chars(value):
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, name)
    return value

def _req_slug(value: Any, name: str) -> str:
    s = _req_clean(value, name, max_len=_b["slug_max"])
    if not _SLUG_RE.fullmatch(s):
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, name)
    return s

def _req_sha256(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, name)
    return value

def _req_nonneg_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, name)
    return value

def validate_panel_id(panel_id: Any) -> str:
    if not isinstance(panel_id, str) or not _PANEL_ID_RE.fullmatch(panel_id):
        raise RegistryError(RegistryErrorCode.INVALID_PANEL_ID, repr(panel_id))
    return panel_id

def compute_render_receipt_sha256(payload: bytes | str | Mapping[str, Any]) -> str:
    """Deterministic lowercase SHA-256 matching ``synth_glyph.studio.snapshot``."""
    raw = payload if isinstance(payload, bytes) else (payload.encode() if isinstance(payload, str) else json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
    return hashlib.sha256(raw).hexdigest()

def verify_uds_socket_security(sock_path: Path) -> None:
    """Fail closed unless ``sock_path`` is a non-symlink ``0o600`` UDS owned by current UID."""
    raw_path = str(sock_path).encode()
    if len(raw_path) > _b["uds_path_max"]:
        raise RegistryError(RegistryErrorCode.UDS_PATH_TOO_LONG, f"{len(raw_path)}>{_b['uds_path_max']}")
    try:
        st = os.lstat(sock_path)
    except OSError as exc:
        code = RegistryErrorCode.UDS_MISSING if isinstance(exc, FileNotFoundError) else RegistryErrorCode.UDS_STAT_FAILED
        raise RegistryError(code, sock_path.name) from exc
    if stat.S_ISLNK(st.st_mode):
        raise RegistryError(RegistryErrorCode.UDS_SYMLINK, sock_path.name)
    if not stat.S_ISSOCK(st.st_mode):
        raise RegistryError(RegistryErrorCode.UDS_NOT_SOCKET, sock_path.name)
    if (mode := stat.S_IMODE(st.st_mode)) != _b["uds_mode"]:
        raise RegistryError(RegistryErrorCode.UDS_INSECURE_MODE, f"{sock_path.name}:{oct(mode)}")
    if st.st_uid != os.getuid():
        raise RegistryError(RegistryErrorCode.UDS_FOREIGN_UID, f"{sock_path.name}:{st.st_uid}")

def discover_panel_sockets(sock_dir: Path, *, strict: bool = True) -> dict[str, Path]:
    """Discover owner-only ``0o600`` ``*.sock`` panels in ``sock_dir`` (bounded)."""
    try:
        st = os.lstat(sock_dir)
    except OSError as exc:
        raise RegistryError(RegistryErrorCode.PANEL_DIR_MISSING, sock_dir.name) from exc
    if stat.S_ISLNK(st.st_mode):
        raise RegistryError(RegistryErrorCode.UDS_SYMLINK, sock_dir.name)
    if not stat.S_ISDIR(st.st_mode):
        raise RegistryError(RegistryErrorCode.PANEL_DIR_MISSING, sock_dir.name)
    if st.st_mode & _b["world_w"]:
        raise RegistryError(RegistryErrorCode.UDS_INSECURE_MODE, sock_dir.name)
    out: dict[str, Path] = {}
    for entry in (e for e in sorted(os.listdir(sock_dir)) if e.endswith(".sock")):
        if len(out) >= _b["mcp_panels_max"]:
            raise RegistryError(RegistryErrorCode.TOO_MANY_PANELS, str(_b["mcp_panels_max"]))
        sp = sock_dir / entry
        if not _PANEL_ID_RE.fullmatch(sp.stem):
            if strict:
                raise RegistryError(RegistryErrorCode.INVALID_PANEL_ID, repr(sp.stem))
            continue
        verify_uds_socket_security(sp)
        out[sp.stem] = sp
    return out

# ── Scoped Viewer Tokens ─────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class ViewerGrant:
    token_id: str
    client_id: str
    workspace_id: str
    allowed_panel_ids: frozenset[str]
    scope: ClientScope
    expires_at_ns: int

@dataclass(slots=True)
class _StoredToken:
    token_id: str
    token_sha256: str
    client_id: str
    workspace_id: str
    allowed_panel_ids: frozenset[str]
    scope: ClientScope
    issued_at_ns: int
    expires_at_ns: int
    revoked: bool = False

def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode()).hexdigest()

class ViewerTokenStore:
    """Scoped viewer token registry using constant-time SHA-256 digest compare."""

    def __init__(self) -> None:
        self._records: list[_StoredToken] = []
        self._by_id: dict[str, _StoredToken] = {}

    def issue(
        self, *, client_id: str, workspace_id: str,
        allowed_panel_ids: frozenset[str] | tuple[str, ...] | set[str],
        scope: ClientScope = ClientScope.READ_TIER, ttl_ns: int | None = None,
        now_ns: int | None = None, token_id: str | None = None,
    ) -> tuple[str, ViewerGrant]:
        _req_slug(client_id, "client_id")
        _req_slug(workspace_id, "workspace_id")
        if not isinstance(scope, ClientScope):
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "scope")
        panels = frozenset(validate_panel_id(pid) for pid in allowed_panel_ids)
        if not panels:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "allowed_panel_ids")
        issued = time.time_ns() if now_ns is None else _req_nonneg_int(now_ns, "now_ns")
        ttl = _b["tok_ttl_ns"] if ttl_ns is None else ttl_ns
        if type(ttl) is not int or ttl <= 0:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "ttl_ns")
        tid = token_id if token_id is not None else f"vt-{secrets.token_hex(8)}"
        _req_slug(tid, "token_id")
        if tid in self._by_id:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "duplicate_token_id")
        raw = secrets.token_urlsafe(_b["tok_bytes"])
        rec = _StoredToken(tid, _hash_token(raw), client_id, workspace_id, panels, scope, issued, issued + ttl)
        self._records.append(rec)
        self._by_id[tid] = rec
        return raw, ViewerGrant(rec.token_id, rec.client_id, rec.workspace_id, rec.allowed_panel_ids, rec.scope, rec.expires_at_ns)

    def revoke(self, token_id: str) -> bool:
        if (rec := self._by_id.get(token_id)) is None:
            return False
        rec.revoked = True
        return True

    def revoke_for_panel(self, panel_id: str) -> int:
        validate_panel_id(panel_id)
        hits = [r for r in self._records if not r.revoked and panel_id in r.allowed_panel_ids]
        for rec in hits:
            rec.revoked = True
        return len(hits)

    def authenticate(self, raw_token: Any, *, workspace_id: str, panel_id: str | None = None, now_ns: int | None = None) -> ViewerGrant:
        """Verify token in constant time; NEVER echoes token material in errors."""
        _req_slug(workspace_id, "workspace_id")
        if panel_id is not None:
            validate_panel_id(panel_id)
        if not isinstance(raw_token, str) or not raw_token:
            raise RegistryError(RegistryErrorCode.UNAUTHORIZED_CLIENT)
        cand = _hash_token(raw_token)
        matched: _StoredToken | None = None
        for rec in self._records:
            if hmac.compare_digest(cand, rec.token_sha256):
                matched = rec
        if matched is None:
            raise RegistryError(RegistryErrorCode.UNAUTHORIZED_CLIENT)
        if matched.revoked:
            raise RegistryError(RegistryErrorCode.TOKEN_REVOKED, matched.token_id)
        ts = time.time_ns() if now_ns is None else _req_nonneg_int(now_ns, "now_ns")
        if ts >= matched.expires_at_ns:
            raise RegistryError(RegistryErrorCode.TOKEN_EXPIRED, matched.token_id)
        if not hmac.compare_digest(matched.workspace_id, workspace_id):
            raise RegistryError(RegistryErrorCode.FOREIGN_WORKSPACE)
        if panel_id is not None and panel_id not in matched.allowed_panel_ids:
            raise RegistryError(RegistryErrorCode.UNAUTHORIZED_PANEL, panel_id)
        return ViewerGrant(matched.token_id, matched.client_id, matched.workspace_id, matched.allowed_panel_ids, matched.scope, matched.expires_at_ns)

def _validate_cursor_params(command: CursorCommandKind, params: Mapping[str, Any]) -> dict[str, Any]:
    keys = set(params.keys())
    str_cmds = {
        CursorCommandKind.SET_TRIAL: ("trial", _b["slug_max"]), CursorCommandKind.SET_FILTER: ("filter_expr", _b["filter_max"]),
        CursorCommandKind.SET_MILESTONE: ("milestone", _b["slug_max"]), CursorCommandKind.SET_GHOST: ("ghost", _b["slug_max"]),
        CursorCommandKind.SET_FAILURE_REASON: ("failure_reason", _b["slug_max"]), CursorCommandKind.SET_CALL_ID: ("call_id", _b["slug_max"]),
    }
    if command in str_cmds:
        fn, cap = str_cmds[command]
        if keys != {fn}:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, f"params.{command.value}")
        return {fn: _req_clean(params[fn], f"params.{fn}", max_len=cap, allow_empty=True)}
    if command is CursorCommandKind.SET_STEP:
        if keys != {"step"}:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "params.set_step")
        return {"step": _req_nonneg_int(params["step"], "params.step")}
    if command is CursorCommandKind.SET_SALIENCY:
        if keys != {"saliency"} or type(params["saliency"]) is not bool:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "params.set_saliency")
        return {"saliency": params["saliency"]}
    if command is CursorCommandKind.CLEAR_FILTERS:
        if keys:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "params.clear_filters")
        return {}
    if command is CursorCommandKind.ADD_ANNOTATION:
        allowed = frozenset({"annotation_id", "author", "trial", "label", "kind", "step", "target", "severity"})
        kind = params.get("kind", "pin")
        if not keys.issubset(allowed) or "label" not in keys or not isinstance(kind, str) or kind not in _ANNOTATION_KINDS:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "params.add_annotation")
        out: dict[str, Any] = {"label": _req_clean(params["label"], "params.label", max_len=_b["label_max"]), "kind": kind}
        if params.get("step") is not None:
            out["step"] = _req_nonneg_int(params["step"], "params.step")
        for opt in ("target", "annotation_id", "author", "trial"):
            if params.get(opt) is not None:
                out[opt] = _req_clean(params[opt], f"params.{opt}", max_len=_b["slug_max"])
        if params.get("severity") is not None:
            if not isinstance(params["severity"], str) or params["severity"] not in _ANNOTATION_SEVERITIES:
                raise RegistryError(RegistryErrorCode.INVALID_FIELD, "params.severity")
            out["severity"] = params["severity"]
        return out
    if keys != {"viewport_mode"} or params["viewport_mode"] not in _VIEWPORT_MODES:
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, "params.viewport_mode")
    return {"viewport_mode": params["viewport_mode"]}

def _exact_keys(raw: Any, expected: frozenset[str], name: str, *, opt: frozenset[str] = frozenset()) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise RegistryError(RegistryErrorCode.INVALID_FIELD, name)
    keys = set(raw.keys())
    if unk := keys - expected:
        raise RegistryError(RegistryErrorCode.UNKNOWN_FIELDS, ",".join(sorted(unk)))
    if miss := (expected - opt) - keys:
        raise RegistryError(RegistryErrorCode.MISSING_FIELDS, ",".join(sorted(miss)))
    return raw

@dataclass(frozen=True, slots=True)
class CursorCommand:
    """Validated ``cursor.command`` envelope routed from agent -> scoped viewer pane."""

    command_id: str
    panel_id: str
    workspace_id: str
    sender_role: SenderRole
    command: CursorCommandKind
    params: Mapping[str, Any]
    emitted_at_ns: int
    expected_revision: int | None = None
    schema: str = CURSOR_COMMAND_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != CURSOR_COMMAND_SCHEMA:
            raise RegistryError(RegistryErrorCode.INVALID_SCHEMA, repr(self.schema))
        _req_slug(self.command_id, "command_id")
        validate_panel_id(self.panel_id)
        _req_slug(self.workspace_id, "workspace_id")
        if not isinstance(self.sender_role, SenderRole) or not isinstance(self.command, CursorCommandKind) or not isinstance(self.params, Mapping):
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "cursor_command")
        _validate_cursor_params(self.command, self.params)
        _req_nonneg_int(self.emitted_at_ns, "emitted_at_ns")
        if self.expected_revision is not None:
            _req_nonneg_int(self.expected_revision, "expected_revision")

    def to_glyph_cursor_command(self, *, source: str = "mcp") -> dict[str, Any]:
        return {"schema": self.schema, "command": self.command.value, "params": _validate_cursor_params(self.command, self.params), "source": _req_clean(source, "source", max_len=_b["slug_max"]), "expected_revision": self.expected_revision}

    def to_uds_rpc(self) -> tuple[str, dict[str, Any]]:
        clean = _validate_cursor_params(self.command, self.params)
        if self.command is CursorCommandKind.ADD_ANNOTATION:
            rp = {k: clean[k] for k in ("label", "kind", "step", "target") if k in clean}
            if self.expected_revision is not None:
                rp["expected_revision"] = self.expected_revision
            return ("annotate", rp)
        patch = {"milestone": "", "failure_reason": "", "call_id": "", "filter_expr": "all"} if self.command is CursorCommandKind.CLEAR_FILTERS else ({"active_tab": clean["viewport_mode"]} if self.command is CursorCommandKind.SWITCH_MODE else dict(clean))
        return ("set_params", {"patch": patch, "expected_revision": self.expected_revision})

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "sender_role": self.sender_role.value, "command": self.command.value, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, raw: Any) -> CursorCommand:
        m = _exact_keys(raw, _CURSOR_CMD_KEYS, "cursor_command", opt=_CURSOR_CMD_OPT)
        try:
            role, cmd = SenderRole(m["sender_role"]), CursorCommandKind(m["command"])
        except ValueError as exc:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, str(exc)) from exc
        return cls(m["command_id"], m["panel_id"], m["workspace_id"], role, cmd, m["params"], m["emitted_at_ns"], m.get("expected_revision"), m["schema"])

# ── Standalone Visuals Registry ──────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class VisualEntry:
    visual_id: str
    title: str
    kind: VisualKind
    status: VisualStatus
    workspace_id: str
    run_id: str
    source_id: str
    view_id: str
    revision: int
    created_at_ns: int
    last_opened_at_ns: int
    origin_conversation_id: str | None = None
    render_receipt_sha256: str | None = None
    source_sha256: str | None = None
    socket_path: str | None = None
    link_group: str = ""
    tags: tuple[str, ...] = ()
    schema: str = VISUAL_ENTRY_SCHEMA
    origin_run_started_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.schema != VISUAL_ENTRY_SCHEMA:
            raise RegistryError(RegistryErrorCode.INVALID_SCHEMA, repr(self.schema))
        validate_panel_id(self.visual_id)
        _req_clean(self.title, "title", max_len=_b["title_max"])
        if not isinstance(self.kind, VisualKind) or not isinstance(self.status, VisualStatus):
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "kind_or_status")
        for nm in ("workspace_id", "run_id", "source_id", "view_id"):
            _req_slug(getattr(self, nm), nm)
        for nm in ("revision", "created_at_ns", "last_opened_at_ns"):
            _req_nonneg_int(getattr(self, nm), nm)
        if self.origin_conversation_id is not None:
            _req_slug(self.origin_conversation_id, "origin_conversation_id")
        if self.origin_run_started_sha256 is not None:
            _req_sha256(self.origin_run_started_sha256, "origin_run_started_sha256")
        if self.render_receipt_sha256 is not None:
            _req_sha256(self.render_receipt_sha256, "render_receipt_sha256")
        if self.status is VisualStatus.SEALED and self.render_receipt_sha256 is None:
            raise RegistryError(RegistryErrorCode.RENDER_RECEIPT_REQUIRED, self.visual_id)
        if self.source_sha256 is not None:
            _req_sha256(self.source_sha256, "source_sha256")
        if self.socket_path is not None:
            _req_clean(self.socket_path, "socket_path", max_len=_b["uds_path_max"])
        _req_clean(self.link_group, "link_group", max_len=_b["slug_max"], allow_empty=True)
        if not isinstance(self.tags, tuple) or len(self.tags) > _b["tags_max"]:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "tags")
        for tag in self.tags:
            _req_slug(tag, "tag")

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "kind": self.kind.value, "status": self.status.value, "tags": list(self.tags)}

    @classmethod
    def from_dict(cls, raw: Any) -> VisualEntry:
        m = _exact_keys(raw, _ENTRY_KEYS, "visual_entry", opt=_ENTRY_OPT)
        try:
            kind, status = VisualKind(m["kind"]), VisualStatus(m["status"])
        except ValueError as exc:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, str(exc)) from exc
        if not isinstance(m["tags"], list):
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "tags")
        return cls(**{**m, "kind": kind, "status": status, "tags": tuple(m["tags"])})

@dataclass(frozen=True, slots=True)
class VisualReopenReceipt:
    visual_id: str
    workspace_id: str
    status: VisualStatus
    revision: int
    reopened_at_ns: int
    render_receipt_sha256: str | None
    origin_conversation_closed: bool | None

class VisualsRegistry:
    """Standalone Visuals Registry surviving originating chat closure."""

    def __init__(self, *, token_store: ViewerTokenStore | None = None) -> None:
        self._entries: dict[str, VisualEntry] = {}
        self._closed_conversations: set[str] = set()
        self.tokens = ViewerTokenStore() if token_store is None else token_store

    def register(self, entry: VisualEntry, *, verify_socket: bool = True) -> VisualEntry:
        if entry.visual_id in self._entries:
            raise RegistryError(RegistryErrorCode.VISUAL_ALREADY_EXISTS, entry.visual_id)
        if len(self._entries) >= _b["entries_max"]:
            raise RegistryError(RegistryErrorCode.REGISTRY_FULL, str(_b["entries_max"]))
        if verify_socket and entry.socket_path is not None:
            verify_uds_socket_security(Path(entry.socket_path))
        self._entries[entry.visual_id] = entry
        return entry

    def get(self, visual_id: str, *, workspace_id: str | None = None) -> VisualEntry:
        validate_panel_id(visual_id)
        if (entry := self._entries.get(visual_id)) is None:
            raise RegistryError(RegistryErrorCode.VISUAL_NOT_FOUND, visual_id)
        if workspace_id is not None and not hmac.compare_digest(entry.workspace_id, workspace_id):
            raise RegistryError(RegistryErrorCode.FOREIGN_WORKSPACE, visual_id)
        return entry

    def mark_conversation_closed(self, conversation_id: str) -> None:
        _req_slug(conversation_id, "conversation_id")
        self._closed_conversations.add(conversation_id)

    def seal(self, visual_id: str, *, render_receipt_sha256: str, workspace_id: str) -> VisualEntry:
        cur = self.get(visual_id, workspace_id=workspace_id)
        _req_sha256(render_receipt_sha256, "render_receipt_sha256")
        sealed = replace(cur, status=VisualStatus.SEALED, render_receipt_sha256=render_receipt_sha256, socket_path=None)
        self._entries[visual_id] = sealed
        return sealed

    def list_visuals(self, *, view_filter: RegistryFilter = RegistryFilter.ALL, workspace_id: str | None = None) -> tuple[VisualEntry, ...]:
        if not isinstance(view_filter, RegistryFilter):
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, "view_filter")
        items = [e for e in self._entries.values() if workspace_id is None or hmac.compare_digest(e.workspace_id, workspace_id)]
        smap = {RegistryFilter.LIVE: VisualStatus.LIVE, RegistryFilter.SEALED: VisualStatus.SEALED, RegistryFilter.TEMPLATE: VisualStatus.TEMPLATE}
        if view_filter in smap:
            items = [e for e in items if e.status is smap[view_filter]]
        if view_filter is RegistryFilter.RECENT:
            items.sort(key=lambda e: (-e.last_opened_at_ns, e.visual_id))
            return tuple(items[: _b["recent_max"]])
        return tuple(sorted(items, key=lambda e: e.visual_id))

    def reopen(self, visual_id: str, *, workspace_id: str, observed_render_payload: bytes | str | Mapping[str, Any] | None = None, observed_render_sha256: str | None = None, now_ns: int | None = None) -> VisualReopenReceipt:
        cur = self.get(visual_id, workspace_id=workspace_id)
        ts = time.time_ns() if now_ns is None else _req_nonneg_int(now_ns, "now_ns")
        actual = compute_render_receipt_sha256(observed_render_payload) if observed_render_payload is not None else observed_render_sha256
        if actual is not None:
            _req_sha256(actual, "observed_render_sha256")
        if cur.render_receipt_sha256 is not None and actual is not None and not hmac.compare_digest(cur.render_receipt_sha256, actual):
            raise RegistryError(RegistryErrorCode.RENDER_RECEIPT_MISMATCH, f"{visual_id}:digest_mismatch")
        updated = replace(cur, last_opened_at_ns=ts)
        self._entries[visual_id] = updated
        closed = True if cur.origin_conversation_id in self._closed_conversations else None
        return VisualReopenReceipt(updated.visual_id, updated.workspace_id, updated.status, updated.revision, ts, actual or updated.render_receipt_sha256, closed)

    def authorize_cursor_command(
        self, command: CursorCommand, *, raw_token: str, now_ns: int | None = None
    ) -> tuple[ViewerGrant, tuple[str, dict[str, Any]]]:
        grant = self.tokens.authenticate(raw_token, workspace_id=command.workspace_id, panel_id=command.panel_id, now_ns=now_ns)
        if grant.scope is ClientScope.READ_ONLY:
            raise RegistryError(RegistryErrorCode.CLIENT_SCOPE_READ_ONLY, command.command.value)
        entry = self.get(command.panel_id, workspace_id=command.workspace_id)
        if entry.socket_path is not None:
            verify_uds_socket_security(Path(entry.socket_path))
        return grant, command.to_uds_rpc()

    def save_atomic(self, path: Path) -> str:
        raw = json.dumps({"schema": VISUAL_REGISTRY_SCHEMA, "entries": [self._entries[k].to_dict() for k in sorted(self._entries)], "closed_conversations": sorted(self._closed_conversations)}, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        path.parent.mkdir(parents=True, exist_ok=True)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            _atomic_write_dir_fd(dfd, path.name, raw, mode=_b["file_mode"])
        finally:
            os.close(dfd)
        return hashlib.sha256(raw).hexdigest()

    @classmethod
    def load_nofollow(cls, path: Path) -> VisualsRegistry:
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            raw = _read_fd_file_nofollow(dfd, path.name, path.name, max_bytes=_b["reg_bytes_max"])
        finally:
            os.close(dfd)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RegistryError(RegistryErrorCode.INVALID_FIELD, f"registry_json:{exc}") from exc
        if not isinstance(data, Mapping) or data.get("schema") != VISUAL_REGISTRY_SCHEMA:
            raise RegistryError(RegistryErrorCode.INVALID_SCHEMA, "visual_registry")
        reg = cls()
        for item in data.get("entries", ()):
            reg.register(VisualEntry.from_dict(item), verify_socket=False)
        for cid in data.get("closed_conversations", ()):
            reg.mark_conversation_closed(cid)
        return reg

# ── Strict dir_fd + O_NOFOLLOW .glyph/ config discovery ──────────────────────

@dataclass(frozen=True, slots=True)
class ConfigAsset:
    layer: ConfigLayer
    category: str
    relative_path: str
    sha256: str
    bytes_total: int
    data: Mapping[str, Any] = field(default_factory=dict)

@dataclass(frozen=True, slots=True)
class HostedConfigDiscovery:
    assets: tuple[ConfigAsset, ...]
    loaded_paths: tuple[str, ...]

def _check_safe_segment(segment: str) -> str:
    if (
        not segment or segment in (".", "..") or "/" in segment or "\\" in segment
        or _has_unsafe_chars(segment)
        or any(ord(c) < _b["ascii_min"] or ord(c) == _b["ascii_del"] for c in segment)
    ):
        raise RegistryError(RegistryErrorCode.CONFIG_TRAVERSAL, repr(segment))
    return segment

def _check_stat_security(st: os.stat_result, label: str, *, expect_dir: bool) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise RegistryError(RegistryErrorCode.CONFIG_SYMLINK, label)
    if expect_dir and not stat.S_ISDIR(st.st_mode):
        raise RegistryError(RegistryErrorCode.CONFIG_NOT_DIR, label)
    if not expect_dir and not stat.S_ISREG(st.st_mode):
        raise RegistryError(RegistryErrorCode.CONFIG_NOT_REGULAR, label)
    if st.st_mode & _b["world_w"]:
        raise RegistryError(RegistryErrorCode.CONFIG_WORLD_WRITABLE, f"{label}:{oct(stat.S_IMODE(st.st_mode))}")
    if st.st_uid != os.getuid():
        raise RegistryError(RegistryErrorCode.CONFIG_FOREIGN_UID, f"{label}:{st.st_uid}")

def _open_nofollow(name: str | Path, label: str, *, expect_dir: bool, dir_fd: int | None = None, allow_missing: bool = False) -> int | None:
    if dir_fd is not None:
        _check_safe_segment(str(name))
    kw: dict[str, Any] = {"dir_fd": dir_fd} if dir_fd is not None else {}
    try:
        st_l = os.lstat(name, **kw)
    except FileNotFoundError as exc:
        if allow_missing:
            return None
        raise RegistryError(RegistryErrorCode.CONFIG_MISSING, label) from exc
    except OSError as exc:
        raise RegistryError(RegistryErrorCode.CONFIG_READ_ERROR, f"{label}:{exc.errno}") from exc
    if stat.S_ISLNK(st_l.st_mode):
        raise RegistryError(RegistryErrorCode.CONFIG_SYMLINK, label)
    if expect_dir and not stat.S_ISDIR(st_l.st_mode):
        raise RegistryError(RegistryErrorCode.CONFIG_NOT_DIR, label)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_DIRECTORY if expect_dir else getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(name, flags, **kw)
    except OSError as exc:
        raise RegistryError(RegistryErrorCode.CONFIG_SYMLINK if exc.errno == errno.ELOOP else RegistryErrorCode.CONFIG_READ_ERROR, f"{label}:{exc.errno}") from exc
    try:
        _check_stat_security(os.fstat(fd), label, expect_dir=expect_dir)
    except Exception:
        os.close(fd)
        raise
    return fd

def _open_dir_nofollow(parent_fd: int, segment: str, label: str) -> int | None:
    return _open_nofollow(segment, label, expect_dir=True, dir_fd=parent_fd, allow_missing=True)

def _read_fd_file_nofollow(parent_fd: int, filename: str, label: str, *, max_bytes: int) -> bytes:
    fd = _open_nofollow(filename, label, expect_dir=False, dir_fd=parent_fd, allow_missing=False)
    assert fd is not None
    with os.fdopen(fd, "rb", closefd=True) as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise RegistryError(RegistryErrorCode.CONFIG_TOO_LARGE, f"{label}:{len(data)}>{max_bytes}")
    return data

def _atomic_write_dir_fd(dir_fd: int, filename: str, data: bytes, *, mode: int) -> None:
    tmp = f".{filename}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode=mode, dir_fd=dir_fd)
    replaced = False
    try:
        with os.fdopen(fd, "wb", closefd=True) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
    finally:
        if not replaced:
            os.unlink(tmp, dir_fd=dir_fd)
    os.fsync(dir_fd)

def _parse_toml_asset(parent_fd: int, filename: str, *, layer: ConfigLayer, category: str, rel_path: str, max_file_bytes: int) -> ConfigAsset:
    raw = _read_fd_file_nofollow(parent_fd, filename, rel_path, max_bytes=max_file_bytes)
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RegistryError(RegistryErrorCode.CONFIG_INVALID_TOML, f"{rel_path}:{exc}") from exc
    return ConfigAsset(layer, category, rel_path, hashlib.sha256(raw).hexdigest(), len(raw), parsed)

def _validate_extra_path_entries(config_data: Mapping[str, Any]) -> None:
    paths_tbl = config_data.get("paths")
    if paths_tbl is None:
        return
    if not isinstance(paths_tbl, Mapping):
        raise RegistryError(RegistryErrorCode.CONFIG_INVALID_TOML, "paths_must_be_table")
    for bucket, vals in paths_tbl.items():
        if not isinstance(vals, list):
            raise RegistryError(RegistryErrorCode.CONFIG_INVALID_TOML, f"paths.{bucket}")
        for raw in vals:
            if not isinstance(raw, str) or not raw or raw.startswith(("/", "\\", "~")) or "\\" in raw:
                raise RegistryError(RegistryErrorCode.CONFIG_TRAVERSAL, f"paths.{bucket}")
            for seg in raw.split("/"):
                _check_safe_segment(seg)

def discover_glyph_config_dir(root_dir: Path, rel_subdir: str = ".glyph", *, layer: ConfigLayer = ConfigLayer.PROJECT, allow_missing: bool = True, max_file_bytes: int = MAX_TOML_BYTES) -> tuple[ConfigAsset, ...]:
    """Discover ``.glyph/`` assets strictly via per-component ``dir_fd`` + ``O_NOFOLLOW``."""
    if not isinstance(rel_subdir, str) or "\\" in rel_subdir or rel_subdir.startswith(("/", "~")):
        raise RegistryError(RegistryErrorCode.CONFIG_TRAVERSAL, repr(rel_subdir))
    segments = [_check_safe_segment(s) for s in rel_subdir.split("/")] if rel_subdir else []
    if (cur_fd := _open_nofollow(root_dir, root_dir.name, expect_dir=True, allow_missing=allow_missing)) is None:
        return ()
    try:
        for seg in segments:
            nxt = _open_dir_nofollow(cur_fd, seg, seg)
            os.close(cur_fd)
            cur_fd = nxt
            if cur_fd is None:
                if allow_missing:
                    return ()
                raise RegistryError(RegistryErrorCode.CONFIG_MISSING, rel_subdir)
        assets, prefix, top = [], f"{rel_subdir}/" if rel_subdir else "", sorted(os.listdir(cur_fd))
        for single, cat in (("config.toml", "config"), ("keymap.toml", "keymap")):
            if single in top:
                asset = _parse_toml_asset(cur_fd, single, layer=layer, category=cat, rel_path=f"{prefix}{single}", max_file_bytes=max_file_bytes)
                if cat == "config":
                    _validate_extra_path_entries(asset.data)
                assets.append(asset)
        for subdir, cat, suffix in (("views", "view", ".glyph.toml"), ("themes", "theme", ".toml"), ("palettes", "palette", ".toml"), ("keymaps", "keymap", ".toml")):
            if subdir not in top or (sub_fd := _open_dir_nofollow(cur_fd, subdir, f"{prefix}{subdir}")) is None:
                continue
            try:
                for name in (n for n in sorted(os.listdir(sub_fd)) if n.endswith(suffix)):
                    if len(assets) >= _b["cfg_files_max"]:
                        raise RegistryError(RegistryErrorCode.CONFIG_TOO_MANY, str(_b["cfg_files_max"]))
                    assets.append(_parse_toml_asset(sub_fd, name, layer=layer, category=cat, rel_path=f"{prefix}{subdir}/{name}", max_file_bytes=max_file_bytes))
            finally:
                os.close(sub_fd)
        return tuple(assets)
    finally:
        if cur_fd is not None:
            os.close(cur_fd)

def resolve_hosted_config_layers(*, workspace_dir: Path, user_config_dir: Path | None = None, run_dir: Path | None = None) -> HostedConfigDiscovery:
    """Discover hosted config assets in precedence order ``user < project < run_sidecar``."""
    collected = list(discover_glyph_config_dir(user_config_dir, "", layer=ConfigLayer.USER, allow_missing=True)) if user_config_dir is not None else []
    collected.extend(discover_glyph_config_dir(workspace_dir, ".glyph", layer=ConfigLayer.PROJECT, allow_missing=True))
    if run_dir is not None and (rfd := _open_nofollow(run_dir, run_dir.name, expect_dir=True, allow_missing=True)) is not None:
        try:
            if "glyph.view.toml" in os.listdir(rfd):
                collected.append(_parse_toml_asset(rfd, "glyph.view.toml", layer=ConfigLayer.RUN_SIDECAR, category="view", rel_path="glyph.view.toml", max_file_bytes=MAX_TOML_BYTES))
        finally:
            os.close(rfd)
    return HostedConfigDiscovery(tuple(collected), tuple(f"{a.layer.value}:{a.relative_path}" for a in collected))
