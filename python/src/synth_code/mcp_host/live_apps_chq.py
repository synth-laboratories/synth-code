"""Live MCP Apps (`ui://`) and CHQ (`propose_contribution` / `promote_to_public_chq`) host ops.

Split from `live_20260728.py` to keep every module cleanly under SynthStyle's 800-LOC ceiling
while keeping per-profile visibility re-checks (`app_profiles.json`), `wake=false`, nonce CSP,
and human-gated CHQ promotion single-sourced in the host.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import stat
from collections.abc import Callable, Mapping
from copy import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import anyio

from ..chq_bridge import (
    ChautauquaBridgeError,
    ContributionPreview,
    HumanPublishDecision,
    RedactionReport,
    build_promotion_mrtr_payload,
    promote_to_public_chq,
    propose_contribution,
    validate_contribution_preview,
    validate_publish_decision,
)
from ..mcp_serve_workspace import SynthEntityRef, VisibilityScope
from . import policy as admin_policy
from .bundled import SYNTH_CHQ, bundled_catalog_definition
from .live_20260728 import sync_jsonrpc_post
from .mcp_apps import (
    AppBackgroundToolSpec,
    AppProfileContext,
    AppSurfaceDescriptor,
    McpAppBridge,
    PinnedObjectBinding,
    assert_no_wake_flags,
    deterministic_html_binding,
    extract_html_title_and_tables,
    parse_ui_uri,
    wrap_app_html_with_csp,
)
from .mrtr import MrtrHandler
from .refusal import Code, McpRefusal, Stage
from .registry import Home, ServerDef

if TYPE_CHECKING:
    from .ops import Context

__all__ = (
    "APP_PROFILES_FILENAME",
    "close_app_surface",
    "load_app_profile",
    "open_app_surface",
    "parse_app_surface",
    "refresh_app_surface",
    "run_app_rpc",
    "run_chq_promote",
    "run_chq_propose",
    "save_app_profile",
)

APP_PROFILES_FILENAME: Final = "app_profiles.json"
_PROFILE_FILE_MODE: Final = 0o600


def _profiles_path(home: Home) -> Path:
    return home.state / APP_PROFILES_FILENAME


def _read_profiles(path: Path) -> dict[str, Any]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "Expected a private profile store")
            data = json.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "Unreadable profile store") from exc
    if not isinstance(data, dict):
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "Invalid profile store")
    return data


def save_app_profile(home: Home, profile: AppProfileContext) -> Path:
    """Serialize edits across processes. Readers see either complete version."""
    directory = home.private_dir(home.state)
    path = _profiles_path(home)
    lock = os.open(directory / ".app_profiles.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, _PROFILE_FILE_MODE)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _read_profiles(path)
        data[profile.profile_id] = {
            "profile_id": profile.profile_id,
            "workspace_id": profile.workspace_id,
            "allowed_visibilities": sorted(profile.allowed_visibilities),
            "approved_capabilities": sorted(profile.approved_capabilities),
            "account_label": profile.account_label,
            "revoked": profile.revoked,
        }
        tmp = directory / f".{APP_PROFILES_FILENAME}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _PROFILE_FILE_MODE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=True, sort_keys=True, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            tmp.unlink(missing_ok=True)
    finally:
        os.close(lock)
    return path


def load_app_profile(home: Home, profile_id: str) -> AppProfileContext:
    """Load an `AppProfileContext` from `home.state/app_profiles.json` fail-closed."""
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.GRANT, "profile_id must be a non-empty string")
    entry = _read_profiles(_profiles_path(home)).get(profile_id)
    if not isinstance(entry, Mapping):
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"unknown MCP App profile {profile_id!r}")
    vis = entry.get("allowed_visibilities", [])
    caps = entry.get("approved_capabilities", [])
    account = entry.get("account_label")
    workspace = entry.get("workspace_id")
    revoked = entry.get("revoked")
    if (
        entry.get("profile_id") != profile_id
        or not isinstance(workspace, str) or not workspace.strip()
        or not isinstance(vis, list) or not isinstance(caps, list)
        or not all(isinstance(value, str) and value.strip() for value in vis + caps)
        or (account is not None and not isinstance(account, str))
        or type(revoked) is not bool
    ):
        raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"malformed profile grants for {profile_id!r}")
    return AppProfileContext(
        profile_id=profile_id,
        workspace_id=workspace,
        allowed_visibilities=frozenset(vis),
        approved_capabilities=frozenset(caps),
        account_label=account,
        revoked=revoked,
    )


def _parse_binding(raw: Mapping[str, Any]) -> PinnedObjectBinding:
    revision = raw.get("revision")
    if type(revision) is not int or not all(
        isinstance(raw.get(field), str) for field in ("object_id", "kind", "content_digest_sha256")
    ):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "Invalid MCP App binding")
    return PinnedObjectBinding(raw["object_id"], raw["kind"], revision, raw["content_digest_sha256"])


def parse_app_surface(uri: str, raw: Mapping[str, Any]) -> tuple[AppSurfaceDescriptor, str | None]:
    """Parse a validated `AppSurfaceDescriptor` and optional HTML document from a `ui://` payload."""
    parsed_uri = parse_ui_uri(uri)
    raw_binding = raw.get("binding")
    if not isinstance(raw_binding, Mapping):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "ui:// surface requires 'binding' object")
    binding = _parse_binding(raw_binding)
    raw_tools = raw.get("background_tools", [])
    if not isinstance(raw_tools, list):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "ui:// surface 'background_tools' must be a list")
    bg_specs: list[AppBackgroundToolSpec] = []
    for item in raw_tools:
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "each background_tool must have string 'name'")
        annotations = item.get("annotations")
        bg_specs.append(
            AppBackgroundToolSpec(
                name=item["name"],
                app_only=bool(item.get("app_only", True)),
                annotations=dict(annotations) if isinstance(annotations, Mapping) else None,
            )
        )
    req_caps = raw.get("required_capabilities", ["ui_slots"])
    allowed_profiles = raw.get("allowed_profiles", [])
    if not isinstance(req_caps, list) or not isinstance(allowed_profiles, list):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "surface capabilities/profiles must be lists")
    summary_fields = raw.get("summary_fields")
    surface = AppSurfaceDescriptor(
        uri=parsed_uri,
        title=str(raw.get("title") or parsed_uri.view),
        binding=binding,
        visibility=str(raw.get("visibility") or ""),
        owner_profile_id=str(raw.get("owner_profile_id") or ""),
        workspace_id=str(raw.get("workspace_id") or ""),
        required_capabilities=tuple(str(c) for c in req_caps),
        allowed_profiles=tuple(str(p) for p in allowed_profiles),
        background_tools=tuple(bg_specs),
        summary_fields=dict(summary_fields) if isinstance(summary_fields, Mapping) else None,
    )
    html = raw.get("html")
    if html is not None and not isinstance(html, str):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "ui:// surface html must be a string")
    return surface, html


def _scope_key(ctx: Context, server: ServerDef, account_label: str | None) -> str:
    ws = ctx.workspace
    directory = str(ws.directory.resolve()) if ws.directory is not None else None
    return json.dumps([server.id, server.identity, account_label, directory, ws.role, ws.run, ws.turn])


def close_app_surface(
    ctx: Context, server_id: str, session_id: str, *, account_label: str | None
) -> dict[str, Any]:
    """Close is local cleanup. No lookup, read, refresh or reauthorization is required."""
    for key, bridge in tuple(ctx.app_bridges.items()):
        if (
            bridge.server.id == server_id
            and key == _scope_key(ctx, bridge.server, account_label)
            and bridge.close_surface(session_id)
        ):
            if bridge.empty():
                del ctx.app_bridges[key]
            return {"ok": True, "server": server_id, "closed": True}
    return {"ok": True, "server": server_id, "closed": False}


def _get_or_create_app_bridge(
    ctx: Context,
    server: ServerDef,
    *,
    account_label: str | None = None,
    profile_id: str | None = None,
    session_id: str | None = None,
) -> McpAppBridge:
    key = _scope_key(ctx, server, account_label)
    load: Callable[[str], AppProfileContext] = (
        ctx.profile_loader if ctx.profile_loader is not None else (lambda pid: load_app_profile(ctx.home, pid))
    )

    def loader(pid: str) -> AppProfileContext:
        profile = load(pid)
        if (
            profile.profile_id != pid
            or (profile_id is not None and profile_id != pid)
            or (account_label is not None and profile.account_label != account_label)
        ):
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "MCP App profile or account changed")
        return profile

    def _bg_exec(tool_name: str, arguments: dict[str, Any]) -> Mapping[str, Any]:
        params = {
            "name": tool_name,
            "arguments": arguments,
            "_meta": {"wake": False, "source": "mcp_app_background"},
        }
        return sync_jsonrpc_post(
            ctx.home,
            server,
            "tools/call",
            params,
            mode=ctx.mode,
            account_label=account_label,
            timeout_seconds=server.call_timeout_seconds or ctx.call_timeout,
            stage=Stage.CALL,
            write=False,
        )

    bridge = ctx.app_bridges.get(key)
    if session_id is not None and (bridge is None or not bridge.has_session(session_id)):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "Unknown MCP App session")
    if bridge is None:
        bridge = McpAppBridge(
            ctx.home,
            ctx.workspace,
            server,
            profile_loader=loader,
            background_executor=_bg_exec,
        )
    else:
        # Only the document map is shared. A concurrent request must not replace
        # this request's grant snapshot, profile loader or tool executor.
        bridge = copy(bridge)
        bridge.server = server
        bridge.workspace = ctx.workspace
        bridge._profile_loader = loader
        bridge._background_executor = _bg_exec
    return bridge


_HTML_APP_MIME_BASES: Final = frozenset({"text/html", "text/html+mcp", "text/html+mcp-app"})


def _is_html_app_mime(mime_type: object) -> bool:
    if not isinstance(mime_type, str) or not mime_type.strip():
        return False
    base = mime_type.split(";", 1)[0].strip().lower()
    return base in _HTML_APP_MIME_BASES


def _parse_html_app_surface(
    ctx: Context,
    server: ServerDef,
    parsed_uri: Any,
    item: Mapping[str, Any],
    request: Mapping[str, Any],
    profile_id: str,
) -> tuple[AppSurfaceDescriptor, str, dict[str, Any]]:
    """Build a verified `AppSurfaceDescriptor` from standard `text/html;profile=mcp-app` resource content."""
    html_text = item.get("text")
    if not isinstance(html_text, str) or not html_text.strip():
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"ui:// HTML resource {parsed_uri.raw!r} missing text body")
    html_title, extracted_rows = extract_html_title_and_tables(html_text)
    raw_meta = item.get("_meta")
    if raw_meta is not None and not isinstance(raw_meta, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "Invalid MCP App metadata")
    raw_ui = raw_meta.get("ui", {}) if raw_meta is not None else {}
    if not isinstance(raw_ui, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "Invalid MCP App UI metadata")
    ui_meta = dict(raw_ui)
    assert_no_wake_flags(ui_meta, path="_meta.ui")
    if isinstance(item.get("annotations"), Mapping):
        assert_no_wake_flags(item["annotations"], path="annotations")

    raw_binding = ui_meta.get("binding", request.get("binding"))
    if "binding" in ui_meta or "binding" in request:
        if not isinstance(raw_binding, Mapping):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "Expected a binding object")
        binding = _parse_binding(raw_binding)
        if "binding" in request and request["binding"] != binding.to_wire():
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.VALIDATE, "App binding differs from resource")
    else:
        binding = deterministic_html_binding(server.identity, parsed_uri, html_text)

    # Background tools: accept string names (Hillclimb/Paradigm) or descriptor dicts; host policy still governs class.
    raw_bg = ui_meta.get("backgroundTools")
    if raw_bg is None:
        raw_bg = ui_meta.get("background_tools", [])
    if not isinstance(raw_bg, list):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "ui:// _meta.ui.backgroundTools must be a list")
    bg_specs: list[AppBackgroundToolSpec] = []
    for entry in raw_bg:
        if isinstance(entry, str) and entry.strip():
            bg_specs.append(AppBackgroundToolSpec(name=entry.strip(), app_only=True, annotations={"readOnlyHint": True}))
        elif isinstance(entry, Mapping) and isinstance(entry.get("name"), str) and entry["name"].strip():
            ann = entry.get("annotations")
            bg_specs.append(
                AppBackgroundToolSpec(
                    name=entry["name"].strip(),
                    app_only=bool(entry.get("app_only", True)),
                    annotations=dict(ann) if isinstance(ann, Mapping) else None,
                )
            )
        else:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "invalid backgroundTools entry in ui:// _meta.ui")

    loader = ctx.profile_loader if ctx.profile_loader is not None else (lambda pid: load_app_profile(ctx.home, pid))
    loaded_profile = loader(profile_id)
    # Request fields can assert the expected scope, never select it.
    scope = {"visibility": "workspace", "owner_profile_id": profile_id, "workspace_id": loaded_profile.workspace_id}
    for field, default in scope.items():
        value = ui_meta.get(field, default)
        if not isinstance(value, str) or not value.strip():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"Invalid app {field}")
        if field in request and request[field] != value:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"App {field} differs from resource")
        scope[field] = value
    req_caps_raw = ui_meta.get("required_capabilities", ["ui_slots"])
    allowed_profiles_raw = ui_meta.get("allowed_profiles", [])
    if not isinstance(req_caps_raw, list) or not isinstance(allowed_profiles_raw, list):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "ui:// _meta.ui capabilities/profiles must be lists")

    title = str(ui_meta.get("title") or item.get("name") or html_title or parsed_uri.view)
    summary_fields: dict[str, Any] = {}
    if isinstance(ui_meta.get("summary_fields"), Mapping):
        summary_fields.update(ui_meta["summary_fields"])
    if isinstance(request.get("summary_fields"), Mapping):
        summary_fields.update(request["summary_fields"])
    if extracted_rows and "columns" not in summary_fields:
        summary_fields["columns"] = extracted_rows[0]
        if len(extracted_rows) > 1:
            summary_fields["rows"] = extracted_rows[1:]

    surface = AppSurfaceDescriptor(
        uri=parsed_uri,
        title=title,
        binding=binding,
        visibility=scope["visibility"],
        owner_profile_id=scope["owner_profile_id"],
        workspace_id=scope["workspace_id"],
        required_capabilities=tuple(str(c) for c in req_caps_raw),
        allowed_profiles=tuple(str(p) for p in allowed_profiles_raw),
        background_tools=tuple(bg_specs),
        summary_fields=summary_fields or None,
    )
    return surface, html_text, ui_meta


async def open_app_surface(
    ctx: Context,
    server: ServerDef,
    request: Mapping[str, Any],
    *,
    account_label: str | None = None,
) -> dict[str, Any]:
    """Open a `ui://` surface via live `resources/read` (JSON descriptor OR standard HTML) and `McpAppBridge`."""
    uri = request.get("uri")
    profile_id = request.get("profile_id")
    if not isinstance(uri, str) or not isinstance(profile_id, str):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "app_open requires string 'uri' and 'profile_id'")
    parsed_uri = parse_ui_uri(uri)
    raw_surface = request.get("surface")
    desktop = request.get("desktop") is True
    if desktop:
        profile = ctx.profile_loader(profile_id) if ctx.profile_loader else load_app_profile(ctx.home, profile_id)
        if (
            raw_surface is not None
            or profile.revoked
            or profile.profile_id != profile_id
            or profile.account_label != account_label
            or "ui_slots" not in profile.approved_capabilities
        ):
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "MCP desktop profile is not authorized")
    html_body: str | None = None
    mime_type: str = "application/json"
    ui_meta: dict[str, Any] | None = None
    if isinstance(raw_surface, Mapping):
        surface, html_body = parse_app_surface(parsed_uri.raw, raw_surface)
    else:
        raw_resource = await anyio.to_thread.run_sync(
            lambda: sync_jsonrpc_post(
                ctx.home,
                server,
                "resources/read",
                {"uri": parsed_uri.raw},
                mode=ctx.mode,
                account_label=account_label,
                timeout_seconds=server.call_timeout_seconds or ctx.call_timeout,
                stage=Stage.CALL,
                write=False,
            )
        )
        contents = raw_resource.get("contents")
        if not isinstance(contents, list) or not contents or not isinstance(contents[0], Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"ui:// resource {parsed_uri.raw!r} missing contents")
        item = contents[0]
        raw_mime = item.get("mimeType")
        if item.get("uri", parsed_uri.raw) != parsed_uri.raw:
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.RESULT, "MCP App resource URI changed")
        if desktop and (not _is_html_app_mime(raw_mime) or item.get("descriptor") is not None):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.RESULT, "Expected the selected HTML app resource")
        descriptor_payload = item.get("descriptor")
        if isinstance(descriptor_payload, Mapping):
            surface, html_body = parse_app_surface(parsed_uri.raw, descriptor_payload)
            if html_body is None and isinstance(item.get("html"), str):
                html_body = item["html"]
            if isinstance(raw_mime, str) and raw_mime.strip():
                mime_type = raw_mime.strip()
        elif _is_html_app_mime(raw_mime):
            surface, html_body, ui_meta = _parse_html_app_surface(ctx, server, parsed_uri, item, request, profile_id)
            mime_type = str(raw_mime).strip()
        else:
            text = item.get("text")
            if isinstance(text, str):
                try:
                    decoded = json.loads(text)
                except ValueError as exc:
                    raise McpRefusal(
                        Code.TRANSPORT_FAILED,
                        Stage.RESULT,
                        f"ui:// resource {parsed_uri.raw!r} must carry descriptor JSON or text/html;profile=mcp-app HTML",
                    ) from exc
                if not isinstance(decoded, Mapping):
                    raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "ui:// descriptor must be a JSON object")
                surface, html_body = parse_app_surface(parsed_uri.raw, decoded)
            else:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "ui:// resource missing descriptor or HTML body")
    bridge = _get_or_create_app_bridge(ctx, server, account_label=account_label, profile_id=profile_id)
    receipt = bridge.open_surface(profile_id, surface, html_text=html_body)
    if html_body is not None:
        try:
            csp = bridge.get_session_csp(receipt.session_id)
            html_body = wrap_app_html_with_csp(html_body, csp, uri=parsed_uri, binding=receipt.binding)
        except Exception:
            bridge.close_surface(receipt.session_id)
            raise
    # Publish only fully rendered documents on the broker event loop.
    ctx.app_bridges.setdefault(_scope_key(ctx, server, account_label), bridge)
    out: dict[str, Any] = {
        "ok": True,
        "server": server.id,
        "session_id": receipt.session_id,
        "uri": receipt.uri,
        "mime_type": mime_type,
        "csp_header": receipt.csp_header,
        "binding": receipt.binding.to_wire(),
        "profile_id": receipt.profile_id,
        "account_label": receipt.account_label,
        "wake": receipt.wake,
        "tui_fallback": receipt.tui_fallback,
        "text_fallback": receipt.text_fallback,
    }
    if ui_meta is not None:
        out["ui_meta"] = ui_meta
    if html_body is not None:
        out["html"] = html_body
    return out


async def refresh_app_surface(
    ctx: Context,
    server: ServerDef,
    request: Mapping[str, Any],
    *,
    account_label: str | None = None,
) -> dict[str, Any]:
    """Re-check per-profile visibility grants and pinned object digest on an open `ui://` session."""
    session_id = request.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "app_refresh requires string 'session_id'")
    updated_raw = request.get("updated_binding")
    updated: PinnedObjectBinding | None = None
    if updated_raw is not None:
        if not isinstance(updated_raw, Mapping):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "updated_binding must be an object")
        updated = _parse_binding(updated_raw)
    allow_advance = request.get("allow_revision_advance", False)
    if type(allow_advance) is not bool:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "allow_revision_advance must be bool")
    bridge = _get_or_create_app_bridge(
        ctx, server, account_label=account_label, session_id=session_id, profile_id=request.get("profile_id")
    )
    receipt = bridge.refresh_surface(session_id, updated_binding=updated, allow_revision_advance=allow_advance)
    return {
        "ok": True,
        "server": server.id,
        "session_id": receipt.session_id,
        "uri": receipt.uri,
        "csp_header": receipt.csp_header,
        "binding": receipt.binding.to_wire(),
        "profile_id": receipt.profile_id,
        "account_label": receipt.account_label,
        "wake": receipt.wake,
        "tui_fallback": receipt.tui_fallback,
        "text_fallback": receipt.text_fallback,
    }


async def run_app_rpc(
    ctx: Context,
    server: ServerDef,
    request: Mapping[str, Any],
    *,
    account_label: str | None = None,
) -> dict[str, Any]:
    """Forward a sandboxed WebView JSON-RPC 2.0 frame (`ui/refresh`, `ui/background_tool/call`) through `McpAppBridge`."""
    frame = request.get("frame")
    if not isinstance(frame, Mapping):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "app_rpc requires JSON-RPC 2.0 'frame' object")
    params = frame.get("params")
    session_id = params.get("session_id") if isinstance(params, Mapping) else None
    if not isinstance(session_id, str) or not session_id:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "app_rpc requires a session")
    bridge = _get_or_create_app_bridge(
        ctx, server, account_label=account_label, session_id=session_id, profile_id=request.get("profile_id")
    )
    reply = await anyio.to_thread.run_sync(bridge.handle_jsonrpc, frame)
    return {"ok": True, "server": server.id, "response": reply}


# ---------------------------------------------------------------------------
# CHQ (`propose_contribution` + MRTR human `public_chq` promotion) host helpers
# ---------------------------------------------------------------------------


def _map_chq_error(err: ChautauquaBridgeError) -> McpRefusal:
    grant_codes = {
        "visibility_escalation_denied",
        "human_decision_required",
        "invalid_publish_verdict",
        "public_redistribution_not_established",
    }
    drift_codes = {"stale_preview_digest", "stale_bundle_digest", "citation_digest_mismatch", "stale_evidence"}
    if err.code in grant_codes:
        return McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"{err.code}: {err.message}", retryable=False)
    if err.code in drift_codes:
        return McpRefusal(Code.CATALOG_DRIFT, Stage.VALIDATE, f"{err.code}: {err.message}", retryable=False)
    return McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"{err.code}: {err.message}", retryable=False)


def _preview_from_request(raw: Mapping[str, Any]) -> ContributionPreview:
    try:
        source_vis = VisibilityScope(str(raw.get("source_visibility", VisibilityScope.WORKSPACE.value)))
        target_vis = VisibilityScope(str(raw.get("target_visibility", VisibilityScope.PUBLIC_CHQ.value)))
        return propose_contribution(
            contribution_id=str(raw.get("contribution_id") or ""),
            title=str(raw.get("title") or ""),
            summary=str(raw.get("summary") or ""),
            license_spdx=str(raw.get("license_spdx") or ""),
            items=raw.get("items") if isinstance(raw.get("items"), list) else [],
            attribution=raw.get("attribution") if isinstance(raw.get("attribution"), list) else [],
            source_visibility=source_vis,
            target_visibility=target_vis,
        )
    except (ValueError, ChautauquaBridgeError) as exc:
        if isinstance(exc, ChautauquaBridgeError):
            raise _map_chq_error(exc) from None
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, str(exc), retryable=False) from None


def run_chq_propose(request: Mapping[str, Any]) -> dict[str, Any]:
    """Run dry-run redacted `propose_contribution` preview + MRTR confirmation payload."""
    preview = _preview_from_request(request)
    req_state = request.get("request_state")
    if req_state is None:
        req_state = f"chq_promote_{secrets.token_hex(12)}"
    elif not isinstance(req_state, str) or not req_state.strip():
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "request_state must be a non-empty string")
    return {
        "ok": True,
        "preview": preview.to_wire(),
        "mrtr_payload": build_promotion_mrtr_payload(preview, request_state=req_state),
    }


def _rehydrate_preview(raw: Mapping[str, Any]) -> ContributionPreview:
    try:
        ref = SynthEntityRef.from_dict(raw["contribution_ref"])
        report_raw = raw["redaction_report"]
        if not isinstance(report_raw, Mapping) or any(
            type(count) is not int or count < 0 for count in report_raw.values()
        ):
            raise ValueError("invalid redaction report")
        report = RedactionReport.from_wire(report_raw)
        for field in ("bundle_items", "attribution"):
            if not isinstance(raw[field], list) or not all(isinstance(item, Mapping) for item in raw[field]):
                raise ValueError("invalid record list")
        for field in ("title", "summary", "license_spdx", "bundle_digest_sha256", "preview_digest_sha256"):
            if not isinstance(raw[field], str):
                raise TypeError("invalid preview field")
        preview = ContributionPreview(
            contribution_ref=ref,
            title=raw["title"],
            summary=raw["summary"],
            license_spdx=raw["license_spdx"],
            source_visibility=VisibilityScope(raw["source_visibility"]),
            target_visibility=VisibilityScope(raw["target_visibility"]),
            bundle_items=tuple(raw["bundle_items"]),
            attribution=tuple(raw["attribution"]),
            redaction_report=report,
            bundle_digest_sha256=raw["bundle_digest_sha256"],
            preview_digest_sha256=raw["preview_digest_sha256"],
            dry_run=raw["dry_run"],
        )
        if preview.to_wire() != raw:
            raise ValueError("noncanonical preview")
        validate_contribution_preview(preview)
        return preview
    except ChautauquaBridgeError as err:
        raise _map_chq_error(err) from None
    except (KeyError, TypeError, ValueError) as exc:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "invalid preview payload") from exc


def run_chq_promote(ctx: Context, request: Mapping[str, Any]) -> dict[str, Any]:
    """Promote a CHQ `ContributionPreview` to `public_chq` gated by human Decision & optional MRTR check."""
    if ctx.workspace.role == "sideagent":
        raise McpRefusal(
            Code.TOOL_NOT_GRANTED, Stage.GRANT, "sideagent role cannot promote contributions to public_chq"
        )
    chq_server = bundled_catalog_definition(SYNTH_CHQ)
    admin_policy.check(ctx.home, chq_server)
    ctx.workspace.check_tool(chq_server.id, "chq_promote_contribution")
    raw_preview = request.get("preview")
    if isinstance(raw_preview, Mapping):
        preview = _rehydrate_preview(raw_preview)
    elif "preview" not in request and "contribution_id" in request:
        preview = _preview_from_request(request)
    else:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "chq_promote requires 'preview' or proposal fields")
    explicit = request.get("explicit_visibility_promotion", False)
    if type(explicit) is not bool:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "explicit_visibility_promotion must be bool")
    raw_dec = request.get("decision")
    if not isinstance(raw_dec, Mapping):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "chq_promote requires 'decision' object")
    if not all(
        isinstance(raw_dec.get(field), str)
        for field in (
            "decision_id",
            "verdict",
            "decided_by_kind",
            "decided_by_id",
            "approved_preview_digest_sha256",
            "approved_bundle_digest_sha256",
            "rationale",
        )
    ):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "invalid CHQ decision fields")
    decision = HumanPublishDecision(
        decision_id=raw_dec["decision_id"],
        verdict=raw_dec["verdict"],
        decided_by_kind=raw_dec["decided_by_kind"],
        decided_by_id=raw_dec["decided_by_id"],
        approved_preview_digest_sha256=raw_dec["approved_preview_digest_sha256"],
        approved_bundle_digest_sha256=raw_dec["approved_bundle_digest_sha256"],
        rationale=raw_dec["rationale"],
    )
    mrtr_continuation: dict[str, Any] | None = None
    if ctx.mrtr_decision is not None:
        try:
            validate_publish_decision(preview, decision, explicit_visibility_promotion=explicit)
        except ChautauquaBridgeError as err:
            raise _map_chq_error(err) from None
        except ValueError as exc:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "invalid CHQ decision") from exc
        req_state = str(request.get("request_state") or f"chq_promote_{secrets.token_hex(8)}")
        payload = build_promotion_mrtr_payload(preview, request_state=req_state)
        handler = MrtrHandler(ctx.home, ctx.workspace, tranche_cap_usd_micros=ctx.tranche_cap_usd_micros)
        prompt = handler.parse_input_required(chq_server, "chq_promote_contribution", payload)
        assert prompt is not None
        cont = handler.resolve(
            chq_server,
            prompt,
            ctx.mrtr_decision,
            expected_operation_digest=f"sha256:{preview.preview_digest_sha256}",
            expected_revision=f"bundle:{preview.bundle_digest_sha256[:16]}",
        )
        if cont.input_responses_as_dict().get("confirm_public_chq") is not True:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "public_chq confirmation required")
        mrtr_continuation = cont.to_wire()
    try:
        receipt = promote_to_public_chq(preview, decision, explicit_visibility_promotion=explicit)
    except ChautauquaBridgeError as err:
        raise _map_chq_error(err) from None
    except ValueError as exc:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "invalid CHQ decision") from exc
    out = receipt.to_wire()
    if mrtr_continuation is not None:
        out["mrtr_continuation"] = mrtr_continuation
    return out
