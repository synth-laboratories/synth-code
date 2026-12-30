"""First-class MCP Apps (`ui://`) host contract & sandboxed bridge (ADR-001 §4.1, §8.3, MCP04).

Enforces:
- Strict `ui://<namespace>/<view>` URI parsing and CSP policy (`default-src 'none'`, nonce-scoped scripts).
- Pinned `(object_id, kind, revision, content_digest_sha256)` binding with drift detection on refresh.
- Per-profile visibility grant re-check on EVERY open and refresh (fail-closed on revocation/out-of-scope).
- App-Only Background Tools with mandatory `wake=false` (passive UI calls can NEVER wake an agent)
  and host-authoritative read-only policy classification (ignoring `readOnlyHint: true` on writes).
- Graceful deterministic TUI / plain-text fallback rendering.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from . import policy as admin_policy
from .mcp_apps_html import extract_html_title_and_tables, format_fallback_cell, wrap_app_html_with_csp
from .refusal import Code, McpRefusal, Stage, redact
from .registry import Home, ServerDef, ToolClass, Workspace, classify, policy_for

__all__ = (
    "ALLOWED_UI_VIEWS",
    "FIRST_PARTY_UI_NAMESPACES",
    "OBJECT_KIND_PREFIXES",
    "VISIBILITY_RANKS",
    "AppBackgroundToolSpec",
    "AppOpenReceipt",
    "AppProfileContext",
    "AppSurfaceDescriptor",
    "McpAppBridge",
    "McpAppCspPolicy",
    "PinnedObjectBinding",
    "UiResourceUri",
    "assert_no_wake_flags",
    "deterministic_html_binding",
    "extract_html_title_and_tables",
    "parse_ui_uri",
    "register_ui_view",
    "render_tui_fallback",
    "unregister_ui_view",
    "wrap_app_html_with_csp",
)

OBJECT_KIND_PREFIXES: Final[dict[str, str]] = {
    "question": "qst",
    "idea": "ida",
    "source": "src",
    "experiment": "exp",
    "result": "res",
    "proof": "prf",
    "job": "job",
    "decision": "dec",
    "research_note": "not",
    "contribution": "cnt",
}
VISIBILITY_RANKS: Final[dict[str, int]] = {
    "private_local": 0,
    "workspace": 1,
    "team_shared": 2,
    "public_chq": 3,
}
FIRST_PARTY_UI_NAMESPACES: Final = frozenset({"synth", "synth-code", "paradigm", "hillclimb", "chq", "v009"})
ALLOWED_UI_VIEWS: Final = frozenset(
    {
        "compare_experiments",
        "inspect_rollout",
        "inspect_proof",
        "review_research",
        "estimate_cost",
        "connections",
        "reader",
        "comparison-canvas",
        "lattice-graph",
        "author-dossier",
        "pareto",
        "checkpoint-tree",
        "compare-runs",
        "claim-graph",
        "experiment-reproduction",
        "workspace-flow",
    }
)
_REGISTERED_UI_VIEWS: dict[str, set[str]] = {}
_WAKE_KEY_ALIASES: Final = frozenset({"wake", "wakeagent", "wake_agent", "wake-agent"})
_MAX_WAKE_DEPTH: Final = 16
_NS_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_VIEW_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_/-]{0,95}$")
_ULID_RE: Final = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_CROCKFORD_B32: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_SHA256_HEX_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_NONCE_RE: Final = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_MAX_TUI_BYTES: Final = 8_192
_MAX_BRIDGE_SESSIONS: Final = 64


@dataclass(frozen=True, slots=True)
class UiResourceUri:
    raw: str
    namespace: str
    view: str


def register_ui_view(namespace: str, view: str) -> None:
    """Register an additional allowed MCP App view under a first-party namespace."""
    if not isinstance(namespace, str) or namespace.strip().lower() not in FIRST_PARTY_UI_NAMESPACES:
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.VALIDATE,
            f"cannot register ui:// view under disallowed namespace {namespace!r}",
        )
    ns = namespace.strip().lower()
    if not isinstance(view, str) or not _VIEW_RE.fullmatch(view) or ".." in view.split("/"):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"malformed ui:// view name {view!r}")
    _REGISTERED_UI_VIEWS.setdefault(ns, set()).add(view)


def unregister_ui_view(namespace: str, view: str) -> bool:
    """Remove a dynamically registered first-party MCP App view."""
    ns = namespace.strip().lower() if isinstance(namespace, str) else ""
    bucket = _REGISTERED_UI_VIEWS.get(ns)
    if not bucket or view not in bucket:
        return False
    bucket.remove(view)
    if not bucket:
        _REGISTERED_UI_VIEWS.pop(ns, None)
    return True


def parse_ui_uri(
    uri: str,
    *,
    extra_views: Mapping[str, Sequence[str]] | Sequence[str] | None = None,
) -> UiResourceUri:
    """Parse and validate a `ui://<namespace>/<view>` MCP App resource URI fail-closed."""
    if not isinstance(uri, str) or not uri.startswith("ui://") or any(ch in uri for ch in ("\r", "\n", "\x00", "\\")):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"invalid MCP App URI {uri!r}")
    parts = urlsplit(uri)
    if parts.scheme != "ui" or parts.username or parts.password or parts.port is not None or parts.query or parts.fragment:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "ui:// URI must not contain credentials, ports, query, or fragment")
    namespace = (parts.hostname or "").lower()
    view = parts.path.lstrip("/")
    if not _NS_RE.fullmatch(namespace) or not _VIEW_RE.fullmatch(view) or ".." in view.split("/"):
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"malformed ui:// namespace or view in {uri!r}")
    if namespace not in FIRST_PARTY_UI_NAMESPACES:
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.VALIDATE,
            f"disallowed MCP App namespace {namespace!r}; must be a first-party namespace",
        )
    allowed = (
        view in ALLOWED_UI_VIEWS
        or (namespace == "hillclimb" and view == "compare")
        or view in _REGISTERED_UI_VIEWS.get(namespace, ())
    )
    if not allowed and extra_views is not None:
        if isinstance(extra_views, Mapping):
            allowed = view in extra_views.get(namespace, ())
        else:
            allowed = view in extra_views
    if not allowed:
        raise McpRefusal(
            Code.ARGUMENTS_INVALID,
            Stage.VALIDATE,
            f"disallowed MCP App view {view!r} for namespace {namespace!r}",
        )
    return UiResourceUri(raw=f"ui://{namespace}/{view}", namespace=namespace, view=view)


def assert_no_wake_flags(value: Any, *, path: str = "frame", depth: int = 0) -> None:
    """Recursively reject any aliased or nested wake flag not strictly equal to False."""
    if depth > _MAX_WAKE_DEPTH:
        raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "MCP App frame exceeds maximum nesting depth")
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key)
            if isinstance(raw_key, str) and raw_key.strip().lower() in _WAKE_KEY_ALIASES and nested is not False:
                raise McpRefusal(
                    Code.TOOL_NOT_GRANTED,
                    Stage.GRANT,
                    f"App-Only MCP bridge strictly enforces wake=false; rejected {path}.{key}={nested!r}",
                )
            assert_no_wake_flags(nested, path=f"{path}.{key}", depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            assert_no_wake_flags(item, path=f"{path}[{idx}]", depth=depth + 1)


@dataclass(frozen=True, slots=True)
class McpAppCspPolicy:
    """Strict Content-Security-Policy for sandboxed MCP App `ui://` rendering."""

    script_nonce: str
    style_nonce: str
    allow_data_images: bool = True

    @classmethod
    def generate(cls, *, allow_data_images: bool = True) -> McpAppCspPolicy:
        return cls(
            script_nonce=secrets.token_urlsafe(24),
            style_nonce=secrets.token_urlsafe(24),
            allow_data_images=allow_data_images,
        )

    def header_value(self) -> str:
        if not _NONCE_RE.fullmatch(self.script_nonce) or not _NONCE_RE.fullmatch(self.style_nonce):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "invalid CSP nonce")
        img_src = "img-src 'self' data:" if self.allow_data_images else "img-src 'none'"
        return "; ".join(
            (
                "default-src 'none'",
                f"script-src 'nonce-{self.script_nonce}'",
                f"style-src 'nonce-{self.style_nonce}'",
                img_src,
                "connect-src 'none'",
                "frame-ancestors 'none'",
                "object-src 'none'",
                "base-uri 'none'",
                "form-action 'none'",
            )
        )


@dataclass(frozen=True, slots=True)
class PinnedObjectBinding:
    """Immutable `(object_id, kind, revision, content_digest_sha256)` binding for an MCP App view."""

    object_id: str
    kind: str
    revision: int
    content_digest_sha256: str

    def __post_init__(self) -> None:
        prefix = OBJECT_KIND_PREFIXES.get(self.kind)
        if prefix is None:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"unknown ResearchObject kind {self.kind!r}")
        expected_prefix = f"{prefix}_"
        if not isinstance(self.object_id, str) or not self.object_id.startswith(expected_prefix):
            raise McpRefusal(
                Code.ARGUMENTS_INVALID,
                Stage.VALIDATE,
                f"object_id {self.object_id!r} must start with {expected_prefix!r} for kind {self.kind!r}",
            )
        suffix = self.object_id[len(expected_prefix) :]
        if not _ULID_RE.fullmatch(suffix):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"object_id {self.object_id!r} has invalid ULID suffix")
        if type(self.revision) is not int or self.revision < 1:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "revision must be a positive int")
        if not isinstance(self.content_digest_sha256, str) or not _SHA256_HEX_RE.fullmatch(self.content_digest_sha256):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "content_digest_sha256 must be 64 lowercase hex chars")

    def to_wire(self) -> dict[str, Any]:
        return {
            "object_id": self.object_id,
            "kind": self.kind,
            "revision": self.revision,
            "content_digest_sha256": self.content_digest_sha256,
        }


@dataclass(frozen=True, slots=True)
class AppProfileContext:
    """Active user/profile visibility & capability grants checked on every MCP App open/refresh."""

    profile_id: str
    workspace_id: str
    allowed_visibilities: frozenset[str]
    approved_capabilities: frozenset[str]
    account_label: str | None = None
    revoked: bool = False

    def check_visibility(
        self,
        *,
        visibility: str,
        owner_profile_id: str,
        workspace_id: str,
        required_capabilities: Sequence[str],
        allowed_profiles: Sequence[str] = (),
    ) -> None:
        if self.revoked:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"profile {self.profile_id!r} grant has been revoked")
        if visibility not in VISIBILITY_RANKS:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.GRANT, f"unknown visibility scope {visibility!r}")
        if "ui_slots" not in self.approved_capabilities:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, f"profile {self.profile_id!r} lacks 'ui_slots' capability")
        if visibility not in self.allowed_visibilities:
            raise McpRefusal(
                Code.TOOL_NOT_GRANTED,
                Stage.GRANT,
                f"profile {self.profile_id!r} is not granted visibility {visibility!r}",
            )
        if visibility == "private_local":
            if self.profile_id != owner_profile_id and self.profile_id not in allowed_profiles:
                raise McpRefusal(
                    Code.TOOL_NOT_GRANTED,
                    Stage.GRANT,
                    f"profile {self.profile_id!r} may not view private_local object owned by {owner_profile_id!r}",
                )
        elif visibility == "workspace" and self.workspace_id != workspace_id:
            raise McpRefusal(
                Code.TOOL_NOT_GRANTED,
                Stage.GRANT,
                f"profile workspace {self.workspace_id!r} does not match object workspace {workspace_id!r}",
            )
        missing = sorted(set(required_capabilities) - self.approved_capabilities)
        if missing:
            raise McpRefusal(
                Code.TOOL_NOT_GRANTED,
                Stage.GRANT,
                f"profile {self.profile_id!r} missing required capabilities: {', '.join(missing)}",
            )
        if allowed_profiles and self.profile_id not in allowed_profiles and self.profile_id != owner_profile_id:
            raise McpRefusal(
                Code.TOOL_NOT_GRANTED,
                Stage.GRANT,
                f"profile {self.profile_id!r} is not in allowed_profiles",
            )


@dataclass(frozen=True, slots=True)
class AppBackgroundToolSpec:
    """Metadata for an App-Only Background Tool (read-only refresh/filter, `wake=false`)."""

    name: str
    app_only: bool = True
    annotations: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class AppSurfaceDescriptor:
    """Declared MCP App surface metadata bound to a server, visibility policy, and pinned object."""

    uri: UiResourceUri
    title: str
    binding: PinnedObjectBinding
    visibility: str
    owner_profile_id: str
    workspace_id: str
    required_capabilities: tuple[str, ...] = ("ui_slots",)
    allowed_profiles: tuple[str, ...] = ()
    background_tools: tuple[AppBackgroundToolSpec, ...] = ()
    summary_fields: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class AppOpenReceipt:
    session_id: str
    uri: str
    csp_header: str
    binding: PinnedObjectBinding
    profile_id: str
    account_label: str | None
    wake: bool
    tui_fallback: str

    @property
    def text_fallback(self) -> str:
        return self.tui_fallback


def deterministic_html_binding(
    identity: str,
    uri: UiResourceUri,
    html_text: str,
    *,
    revision: int = 1,
) -> PinnedObjectBinding:
    """Derive a deterministic `PinnedObjectBinding` pinned to the SHA-256 digest of `html_text`."""
    kind = "source" if uri.namespace == "paradigm" else ("experiment" if uri.namespace == "hillclimb" else "result")
    prefix = OBJECT_KIND_PREFIXES[kind]
    id_seed = hashlib.sha256(f"{identity}:{uri.raw}".encode()).digest()
    # A 128-bit ULID has just three significant bits in the first character.
    ulid = _CROCKFORD_B32[id_seed[0] & 7] + "".join(_CROCKFORD_B32[b & 31] for b in id_seed[1:26])
    content_digest = hashlib.sha256(html_text.encode("utf-8")).hexdigest()
    return PinnedObjectBinding(
        object_id=f"{prefix}_{ulid}",
        kind=kind,
        revision=revision,
        content_digest_sha256=content_digest,
    )


def _format_plain_text_table(rows: Sequence[Sequence[object]]) -> list[str]:
    if not rows:
        return []
    width = max(len(row) for row in rows)
    normalized: list[list[str]] = []
    for idx, row in enumerate(rows):
        is_header = idx == 0
        pad = "" if is_header else "Unavailable"
        cells = [redact(format_fallback_cell(cell, is_header=is_header)) for cell in row]
        cells.extend([pad] * (width - len(cells)))
        normalized.append(cells)
    col_widths = [max(len(r[i]) for r in normalized) for i in range(width)]
    out = ["  | " + " | ".join(normalized[0][i].ljust(col_widths[i]) for i in range(width)) + " |"]
    out.append("  | " + " | ".join("-" * max(3, col_widths[i]) for i in range(width)) + " |")
    for row in normalized[1:]:
        out.append("  | " + " | ".join(row[i].ljust(col_widths[i]) for i in range(width)) + " |")
    return out


def render_tui_fallback(
    surface: AppSurfaceDescriptor,
    *,
    live_state: Mapping[str, Any] | None = None,
    table_rows: Sequence[Sequence[object]] | None = None,
) -> str:
    """Render a deterministic, bounded plain-text TUI fallback (including table rows) for a `ui://` surface."""
    fields = dict(surface.summary_fields or {})
    if live_state:
        fields.update(live_state)
    lines = [
        f"[MCP App] {redact(surface.title)} ({surface.uri.raw})",
        (f"Pinned: {surface.binding.kind} {surface.binding.object_id} rev={surface.binding.revision} "
         f"sha256={surface.binding.content_digest_sha256[:16]}..."),
        f"Visibility: {surface.visibility}",
    ]
    rendered_rows: list[list[object]] = []
    if table_rows:
        rendered_rows = [list(row) for row in table_rows]
    elif isinstance(fields.get("columns"), Sequence) and not isinstance(fields.get("columns"), (str, bytes)):
        cols = [str(c) for c in fields["columns"]]
        raw_rows = fields.get("rows")
        rendered_rows = [list(cols)]
        if isinstance(raw_rows, Sequence) and not isinstance(raw_rows, (str, bytes)):
            for row in raw_rows:
                if isinstance(row, Mapping):
                    rendered_rows.append([row.get(c) for c in cols])
                elif isinstance(row, Sequence) and not isinstance(row, (str, bytes)):
                    rendered_rows.append(list(row))
    if rendered_rows:
        lines.extend(_format_plain_text_table(rendered_rows))
    for key in sorted(fields):
        if key in ("columns", "rows") and rendered_rows:
            continue
        val = json.dumps(fields[key], sort_keys=True, ensure_ascii=True)
        lines.append(f"  {key}: {redact(val)}")
    rendered = "\n".join(lines)
    encoded = rendered.encode("utf-8")
    if len(encoded) > _MAX_TUI_BYTES:
        return encoded[: _MAX_TUI_BYTES - 16].decode("utf-8", errors="ignore") + "\n...[truncated]"
    return rendered


@dataclass(frozen=True, slots=True)
class _Session:
    surface: AppSurfaceDescriptor
    csp: McpAppCspPolicy
    profile_id: str
    account: str | None
    workspace_id: str


class McpAppBridge:
    """Sandboxed JSON-RPC host bridge for MCP Apps (`ui://`).

    Re-checks per-profile visibility on every `ui/open` and `ui/refresh`, enforces `wake=false`
    on every App-Only Background Tool call, and refuses any mutating tool under background refresh
    even if the server annotates it `readOnlyHint: true`.
    """

    def __init__(
        self,
        home: Home,
        workspace: Workspace,
        server: ServerDef,
        *,
        profile_loader: Callable[[str], AppProfileContext],
        background_executor: Callable[[str, dict[str, Any]], Mapping[str, Any]],
    ) -> None:
        self.home = home
        self.workspace = workspace
        self.server = server
        self._profile_loader = profile_loader
        self._background_executor = background_executor
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}

    def _authorize_surface(self, profile_id: str, surface: AppSurfaceDescriptor) -> AppProfileContext:
        admin_policy.check(self.home, self.server)
        self.workspace.check_server(self.server.id)
        profile = self._profile_loader(profile_id)
        if profile.profile_id != profile_id:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "MCP App profile changed")
        profile.check_visibility(
            visibility=surface.visibility,
            owner_profile_id=surface.owner_profile_id,
            workspace_id=surface.workspace_id,
            required_capabilities=surface.required_capabilities,
            allowed_profiles=surface.allowed_profiles,
        )
        return profile

    def open_surface(
        self,
        profile_id: str,
        surface: AppSurfaceDescriptor,
        *,
        html_text: str | None = None,
    ) -> AppOpenReceipt:
        profile = self._authorize_surface(profile_id, surface)
        csp = McpAppCspPolicy.generate()
        session_id = "ui_" + hashlib.sha256(
            f"{self.server.identity}:{surface.uri.raw}:{profile.profile_id}:{secrets.token_hex(8)}".encode()
        ).hexdigest()[:24]
        table_rows: list[list[str]] | None = None
        if html_text is not None:
            _, extracted_rows = extract_html_title_and_tables(html_text)
            # A header-only HTML shell gets its measurements from the structured summary.
            rows = (surface.summary_fields or {}).get("rows")
            has_rows = isinstance(rows, Sequence) and not isinstance(rows, (str, bytes))
            if extracted_rows and (len(extracted_rows) > 1 or not has_rows):
                table_rows = extracted_rows
        receipt = AppOpenReceipt(
            session_id=session_id,
            uri=surface.uri.raw,
            csp_header=csp.header_value(),
            binding=surface.binding,
            profile_id=profile.profile_id,
            account_label=profile.account_label,
            wake=False,
            tui_fallback=render_tui_fallback(surface, table_rows=table_rows),
        )

        with self._lock:
            if len(self._sessions) >= _MAX_BRIDGE_SESSIONS or session_id in self._sessions:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CALL, "MCP App session unavailable")
            self._sessions[session_id] = _Session(
                surface, csp, profile.profile_id, profile.account_label, profile.workspace_id
            )
        return receipt

    def empty(self) -> bool:
        with self._lock:
            return not self._sessions

    def has_session(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._sessions

    def close_surface(self, session_id: str) -> bool:
        """Forget only the selected document, without touching the profile grant."""
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def _session(self, session_id: str) -> _Session:
        with self._lock:
            entry = self._sessions.get(session_id)
        if entry is None:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "Unknown MCP App session")
        return entry

    def get_session_csp(self, session_id: str) -> McpAppCspPolicy:
        return self._session(session_id).csp

    def _reauthorize(self, entry: _Session) -> AppProfileContext:
        profile = self._authorize_surface(entry.profile_id, entry.surface)
        if profile.account_label != entry.account or profile.workspace_id != entry.workspace_id:
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "MCP App account or workspace changed")
        return profile

    def refresh_surface(
        self,
        session_id: str,
        *,
        updated_binding: PinnedObjectBinding | None = None,
        allow_revision_advance: bool = False,
    ) -> AppOpenReceipt:
        entry = self._session(session_id)
        surface = entry.surface
        profile = self._reauthorize(entry)
        csp = McpAppCspPolicy.generate()
        binding = surface.binding
        if updated_binding is not None:
            if updated_binding.object_id != binding.object_id or updated_binding.kind != binding.kind:
                raise McpRefusal(Code.CATALOG_DRIFT, Stage.VALIDATE, "MCP App refresh cannot change pinned object identity")
            if updated_binding.revision < binding.revision:
                raise McpRefusal(Code.CATALOG_DRIFT, Stage.VALIDATE, "MCP App refresh cannot roll back pinned revision")
            if updated_binding.revision == binding.revision and (
                updated_binding.content_digest_sha256 != binding.content_digest_sha256
            ):
                raise McpRefusal(
                    Code.CATALOG_DRIFT,
                    Stage.VALIDATE,
                    "pinned object content_digest_sha256 drifted at the same revision",
                )
            if updated_binding.revision > binding.revision and not allow_revision_advance:
                raise McpRefusal(
                    Code.CATALOG_DRIFT,
                    Stage.VALIDATE,
                    "pinned object revision advanced without explicit allow_revision_advance=True",
                )
            binding = updated_binding
            surface = AppSurfaceDescriptor(
                uri=surface.uri,
                title=surface.title,
                binding=binding,
                visibility=surface.visibility,
                owner_profile_id=surface.owner_profile_id,
                workspace_id=surface.workspace_id,
                required_capabilities=surface.required_capabilities,
                allowed_profiles=surface.allowed_profiles,
                background_tools=surface.background_tools,
                summary_fields=surface.summary_fields,
            )
        receipt = AppOpenReceipt(
            session_id=session_id,
            uri=surface.uri.raw,
            csp_header=csp.header_value(),
            binding=binding,
            profile_id=profile.profile_id,
            account_label=profile.account_label,
            wake=False,
            tui_fallback=render_tui_fallback(surface),
        )

        # Authorization may have overlapped close or a newer refresh.
        with self._lock:
            if self._sessions.get(session_id) is not entry:
                raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "MCP App session changed")
            self._sessions[session_id] = _Session(
                surface, csp, profile.profile_id, profile.account_label, profile.workspace_id
            )
        return receipt

    def handle_jsonrpc(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Handle one sandboxed JSON-RPC 2.0 frame from an MCP App WebView."""
        if not isinstance(request, Mapping) or request.get("jsonrpc") != "2.0":
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "MCP App frame must be JSON-RPC 2.0")
        req_id = request.get("id")
        method = request.get("method")
        params = request.get("params")
        if not isinstance(method, str) or not isinstance(params, Mapping):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "MCP App frame requires method and params object")
        # P1-08: Deeply reject nested/aliased wake flags on BOTH ui/refresh AND ui/background_tool/call!
        assert_no_wake_flags(request, path="frame")
        if method == "ui/refresh":
            receipt = self.refresh_surface(str(params.get("session_id") or ""))
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "session_id": receipt.session_id,
                    "uri": receipt.uri,
                    "binding": receipt.binding.to_wire(),
                    "wake": False,
                    "tui_fallback": receipt.tui_fallback,
                    "text_fallback": receipt.text_fallback,
                },
            }
        if method == "ui/background_tool/call":
            return self._call_background_tool(req_id, params)
        raise McpRefusal(Code.TOOL_UNKNOWN, Stage.REQUEST, f"unsupported MCP App bridge method {method!r}")

    def _call_background_tool(self, req_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("session_id") or "")
        assert_no_wake_flags(params, path="params")
        entry = self._session(session_id)
        surface = entry.surface
        self._reauthorize(entry)
        tool_name = params.get("tool")
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "background tool call requires 'tool' name")
        spec = next((t for t in surface.background_tools if t.name == tool_name), None)
        if spec is None or not spec.app_only:
            raise McpRefusal(
                Code.TOOL_NOT_GRANTED,
                Stage.GRANT,
                f"tool {tool_name!r} is not declared as an App-Only Background Tool on {surface.uri.raw}",
            )
        self.workspace.check_tool(self.server.id, tool_name)
        # Host policy classifies independently; server readOnlyHint: true CANNOT smuggle writes!
        tool_class = classify(policy_for(self.server), tool_name, dict(spec.annotations or {}))
        if tool_class is not ToolClass.READ:
            raise McpRefusal(
                Code.RUN_WRITE_REFUSED,
                Stage.GRANT,
                f"background tool {tool_name!r} is classified as write by host policy and refused",
            )
        arguments = params.get("arguments", {})
        if not isinstance(arguments, Mapping):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "background tool arguments must be an object")
        if self._session(session_id) is not entry:
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "MCP App session changed")
        result = self._background_executor(tool_name, dict(arguments))
        # A completed read may belong to a document closed or replaced during the call.
        self._reauthorize(entry)
        if self._session(session_id) is not entry:
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "MCP App session changed")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tool": tool_name,
                "wake": False,
                "binding": surface.binding.to_wire(),
                "data": dict(result),
            },
        }
