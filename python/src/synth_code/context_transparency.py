"""Effective-source transparency, redaction, and structured snapshots for `/context`.

Every helper here reads live workspace and user-home sources directly on demand (no module-level
caches) so edits to `AGENTS.md`, workspace skills, workspace profiles, or `synth-code.toml` are
reflected immediately in a fresh session. Optional feature modules (`memory`, `research_record`,
`mcp_host`) are imported lazily behind `feature_available` checks so feature-scoped builds drop
them cleanly.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import downloaded_packs, downloaded_skills, skills
from .edition import EditionUnavailable, Feature, feature_available
from .extension_downloads import DownloadRefused
from .labels import code_label
from .limits import LIMITS
from .redact import redact

__all__ = [
    "CONTEXT_TRANSPARENCY_SCHEMA",
    "SHORT_DIGEST_CHARS",
    "McpServerView",
    "MemoryTransparencyView",
    "ResearchRecordStatusView",
    "RoleProfileView",
    "RolesSummaryView",
    "SkillSourceView",
    "discover_skill_sources",
    "gather_mcp_servers",
    "gather_memory_transparency",
    "gather_roles_summary",
    "plugin_tier",
    "read_workspace_toml",
    "redact_text",
    "short_digest",
    "workspace_relative_path",
]

CONTEXT_TRANSPARENCY_SCHEMA = "synth.context-transparency.v1"
SHORT_DIGEST_CHARS = LIMITS.context_digest_chars
_BYTES_PER_TOKEN = 4
_HOME_ENV = "SYNTH_CODE_HOME"
_DEFAULT_HOME_DIR = ".synth-code"
_WORKSPACE_CONFIG = "synth-code.toml"
_PROFILE_REL = Path(".synth-code") / "profile.json"
_WORKSPACE_SKILL_DIRS = (Path(".agents") / "skills", Path(".synth-code") / "skills")
_STANDARD_SIDE_ROLES = ("advisor", "manager", "visualizer")
_EXPERIMENTAL_PACKS = frozenset({"gepa-ai", "dspy", "tracepress", "docker"})
_ENABLED_PLUGIN_STATES = frozenset(
    {"ready", "owner_approved", "environment_missing", "not_enableable", "runtime"}
)
_SKILL_MAX_BYTES = LIMITS.context_skill_bytes
_CONFIG_MAX_BYTES = LIMITS.context_config_bytes

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|password|passwd|authorization|bearer|"
    r"credential|private[_-]?key|access[_-]?key|refresh[_-]?token|client[_-]?secret|"
    r"auth[_-]?header|headers?|env(?:_vars?)?)"
)
_EXTRA_SECRET_SUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Strip userinfo from URLs (https://user:pass@host -> https://[REDACTED]@host).
    (re.compile(r"(https?://)([^/@\s]+@)"), r"\1[REDACTED]@"),
    # Strip sensitive query parameter values.
    (
        re.compile(r"(?i)([?&](?:api[_-]?key|key|token|secret|access_token|auth)=)[^&\s]+"),
        r"\1[REDACTED]",
    ),
    # Catch shorter provider/workspace test keys as well as Slack and Google API keys.
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}\b"), "[REDACTED:provider_key]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b"), "[REDACTED:token]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"), "[REDACTED:provider_key]"),
    (
        re.compile(
            r"(?i)(\b[A-Z0-9_]*(?:API[_-]?KEY|SECRET|TOKEN|PASSWORD|PASSWD)"
            r"[A-Z0-9_]*\s*[:=]\s*)['\"]?[^\s'\"]{4,}['\"]?"
        ),
        r"\1[REDACTED:credential_assignment]",
    ),
)


@dataclass(frozen=True, slots=True)
class SkillSourceView:
    """One effective skill discovered across workspace, user, or bundled scopes."""

    name: str
    scope: Literal["workspace", "user", "bundled"]
    status: str
    audience: str = "agent"
    path: str | None = None
    size: int | None = None
    sha256: str | None = None
    pinned: bool = False
    read: bool = False
    operator_only: bool = False
    error: str | None = None

    @property
    def sha256_short(self) -> str | None:
        return short_digest(self.sha256)

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "scope": self.scope,
            "status": self.status,
            "audience": self.audience,
            "path": self.path,
            "bytes": self.size,
            "sha256": self.sha256,
            "sha256_short": self.sha256_short,
            "pinned": self.pinned,
            "read": self.read,
            "operator_only": self.operator_only,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class ResearchRecordStatusView:
    """Workspace-scoped research record availability, selection counts, and budget."""

    available: bool
    active_entries: int = 0
    selected_entries: int = 0
    omitted_entries: int = 0
    omitted_by_budget: int = 0
    omitted_by_limit: int = 0
    superseded_entries: int = 0
    withdrawn_entries: int = 0
    used_bytes: int = 0
    budget_bytes: int = 0
    estimated_tokens: int = 0
    log_sha256: str | None = None
    error: str | None = None

    @property
    def log_sha256_short(self) -> str | None:
        return short_digest(self.log_sha256)

    def to_payload(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "active_entries": self.active_entries,
            "selected_entries": self.selected_entries,
            "omitted_entries": self.omitted_entries,
            "omitted_by_budget": self.omitted_by_budget,
            "omitted_by_limit": self.omitted_by_limit,
            "superseded_entries": self.superseded_entries,
            "withdrawn_entries": self.withdrawn_entries,
            "used_bytes": self.used_bytes,
            "budget_bytes": self.budget_bytes,
            "estimated_tokens": self.estimated_tokens,
            "log_sha256": self.log_sha256,
            "log_sha256_short": self.log_sha256_short,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class MemoryTransparencyView:
    """Effective memory and research-record state for the active workspace."""

    enabled: bool
    opt_in_status: str
    workspace_scope: str
    index_path: str | None = None
    index_exists: bool = False
    index_bytes: int | None = None
    index_budget_bytes: int = 0
    index_estimated_tokens: int | None = None
    index_sha256: str | None = None
    index_loaded_in_core: bool = False
    stores: tuple[str, ...] = ()
    research_record: ResearchRecordStatusView | None = None

    @property
    def index_sha256_short(self) -> str | None:
        return short_digest(self.index_sha256)

    def to_payload(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "opt_in_status": self.opt_in_status,
            "workspace_scope": self.workspace_scope,
            "index": {
                "path": self.index_path,
                "exists": self.index_exists,
                "bytes": self.index_bytes,
                "budget_bytes": self.index_budget_bytes,
                "estimated_tokens": self.index_estimated_tokens,
                "sha256": self.index_sha256,
                "sha256_short": self.index_sha256_short,
                "loaded_in_core": self.index_loaded_in_core,
            },
            "stores": list(self.stores),
            "research_record": (
                None if self.research_record is None else self.research_record.to_payload()
            ),
        }


@dataclass(frozen=True, slots=True)
class McpServerView:
    """Configured MCP server summary (names, enablement, roles; zero secrets)."""

    name: str
    enabled: bool
    trusted: bool | None = None
    roles: tuple[str, ...] = ()
    source: str = "workspace"
    transport: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "trusted": self.trusted,
            "roles": list(self.roles),
            "source": self.source,
            "transport": self.transport,
        }


@dataclass(frozen=True, slots=True)
class RoleProfileView:
    """One active role profile and its strictly redacted effective model binding."""

    role: str
    label: str
    enabled: bool = True
    binding: str = "unconfigured"
    effort: str | None = None
    context_doc: str | None = None
    source: str = "default"
    override_sha256: str | None = None

    @property
    def override_sha256_short(self) -> str | None:
        return short_digest(self.override_sha256)

    def to_payload(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "label": self.label,
            "enabled": self.enabled,
            "binding": self.binding,
            "effort": self.effort,
            "context_doc": self.context_doc,
            "source": self.source,
            "override_sha256": self.override_sha256,
            "override_sha256_short": self.override_sha256_short,
        }


@dataclass(frozen=True, slots=True)
class RolesSummaryView:
    """Effective role profiles and workspace customization provenance."""

    profile_source: str = "default"
    profile_path: str | None = None
    profile_sha256: str | None = None
    temper_config_path: str | None = None
    temper_config_sha256: str | None = None
    roles: tuple[RoleProfileView, ...] = ()

    @property
    def profile_sha256_short(self) -> str | None:
        return short_digest(self.profile_sha256)

    @property
    def temper_config_sha256_short(self) -> str | None:
        return short_digest(self.temper_config_sha256)

    def to_payload(self) -> dict[str, Any]:
        return {
            "profile_source": self.profile_source,
            "profile_path": self.profile_path,
            "profile_sha256": self.profile_sha256,
            "profile_sha256_short": self.profile_sha256_short,
            "temper_config_path": self.temper_config_path,
            "temper_config_sha256": self.temper_config_sha256,
            "temper_config_sha256_short": self.temper_config_sha256_short,
            "items": [role.to_payload() for role in self.roles],
        }


def short_digest(digest: str | None) -> str | None:
    if not digest:
        return None
    return digest[:SHORT_DIGEST_CHARS]


def _estimate_tokens(size: int | None) -> int | None:
    return -(-size // _BYTES_PER_TOKEN) if type(size) is int and size >= 0 else None


def redact_text(value: str) -> str:
    """Strip secrets, provider keys, bearer tokens, and URL credentials from display strings."""
    cleaned, _ = redact(value)
    for pattern, replacement in _EXTRA_SECRET_SUBS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _home_relative(path: Path) -> str:
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(path)


def workspace_relative_path(path: Path, workspace: Path | None) -> str:
    """Return workspace-relative POSIX path when inside `workspace`, else home-relative."""
    if workspace is not None:
        try:
            rel = path.resolve().relative_to(workspace.resolve())
            return rel.as_posix()
        except (ValueError, OSError):
            pass
    return _home_relative(path)


def _synth_code_home() -> Path:
    override = os.environ.get(_HOME_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / _DEFAULT_HOME_DIR


def _read_bounded_bytes(path: Path, *, max_bytes: int) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"file exceeds {max_bytes} bytes")
    return raw


def read_workspace_toml(workspace: Path | None) -> tuple[dict[str, Any], str | None, str | None]:
    """Read `<workspace>/synth-code.toml` freshly from disk.

    Returns `(parsed_mapping, relative_path, sha256_hex)`. Malformed or missing files return
    empty mapping so `/context` never crashes.
    """
    if workspace is None:
        return {}, None, None
    config_path = workspace / _WORKSPACE_CONFIG
    if not config_path.is_file() or config_path.is_symlink():
        return {}, None, None
    try:
        raw = _read_bounded_bytes(config_path, max_bytes=_CONFIG_MAX_BYTES)
        digest = hashlib.sha256(raw).hexdigest()
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        return {}, _WORKSPACE_CONFIG, None
    if not isinstance(parsed, dict):
        return {}, _WORKSPACE_CONFIG, digest
    return parsed, _WORKSPACE_CONFIG, digest


def _read_workspace_profile(workspace: Path | None) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Read `<workspace>/.synth-code/profile.json` freshly from disk."""
    if workspace is None:
        return None, None, None
    target = workspace / _PROFILE_REL
    if not target.is_file() or target.is_symlink():
        return None, None, None
    try:
        raw = _read_bounded_bytes(target, max_bytes=_CONFIG_MAX_BYTES)
        digest = hashlib.sha256(raw).hexdigest()
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, _PROFILE_REL.as_posix(), None
    if not isinstance(parsed, dict):
        return None, _PROFILE_REL.as_posix(), digest
    return parsed, _PROFILE_REL.as_posix(), digest


def _provider_label(provider: str) -> str:
    return {
        "inkling-2-mini": "Synth",
        "chatgpt-subscription": "Codex",
    }.get(provider, provider)


def _format_binding(raw: object) -> str:
    """Format a model binding string cleanly and redact any embedded secrets."""
    if raw is None:
        return "unconfigured"
    if isinstance(raw, Mapping):
        # Never expose sensitive fields such as api_key, token, headers, or env.
        safe_parts: list[str] = []
        provider = raw.get("provider")
        model = raw.get("model")
        effort = raw.get("effort")
        tier = raw.get("tier") or raw.get("service_tier")
        if isinstance(provider, str) and provider.strip():
            safe_parts.append(redact_text(_provider_label(provider.strip())))
        if isinstance(model, str) and model.strip():
            safe_parts.append(redact_text(model.strip()))
        detail = " / ".join(safe_parts)
        extras = [
            redact_text(str(item).strip())
            for item in (effort, tier)
            if isinstance(item, str) and item.strip()
        ]
        if detail and extras:
            return f"{detail} ({', '.join(extras)})"
        if detail:
            return detail
        # Fallback for other non-sensitive string fields, strictly excluding sensitive keys.
        for key, value in sorted(raw.items()):
            if _SENSITIVE_KEY_RE.search(str(key)):
                continue
            if isinstance(value, str) and value.strip():
                return redact_text(value.strip())
        return "unconfigured"
    text = str(raw).strip()
    if not text:
        return "unconfigured"
    if text == "inkling-2-mini":
        return "Synth / inkling-2-mini"
    if text == "chatgpt-subscription":
        return "Codex / gpt-6.2-sol"
    return redact_text(text)


def _in_guide_index(guide: Mapping[str, Any]) -> bool:
    return "audience" not in guide or guide.get("audience") == "agent"


def _scan_skill_dir(
    base: Path,
    *,
    scope: Literal["workspace", "user"],
    workspace: Path | None,
    pinned_set: frozenset[str],
    read_guides: frozenset[str],
    seen: dict[str, SkillSourceView],
) -> None:
    if not base.is_dir() or base.is_symlink():
        return
    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name)
    except OSError:
        return
    resolved_workspace = workspace.resolve() if workspace is not None else None
    for child in entries:
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        skill_file = child / "SKILL.md"
        if not skill_file.is_file() or skill_file.is_symlink():
            continue
        if scope == "workspace" and resolved_workspace is not None:
            try:
                skill_file.resolve().relative_to(resolved_workspace)
            except (ValueError, OSError):
                continue
        rel_path = (
            workspace_relative_path(skill_file, workspace)
            if scope == "workspace"
            else _home_relative(skill_file)
        )
        try:
            raw = _read_bounded_bytes(skill_file, max_bytes=_SKILL_MAX_BYTES)
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            name = child.name
            if name not in seen:
                seen[name] = SkillSourceView(
                    name=name,
                    scope=scope,
                    status="unreadable",
                    audience="undeclared",
                    path=rel_path,
                    error=redact_text(str(exc)),
                )
            continue
        declared_name = redact_text(skills.guide_field(text, "name") or child.name)
        audience = redact_text(skills.guide_audience(text) or "agent")
        digest = hashlib.sha256(raw).hexdigest()
        is_pinned = declared_name in pinned_set
        is_read = declared_name in read_guides
        operator_only = audience == "operator"
        status = (
            "pinned"
            if is_pinned
            else "operator_only"
            if operator_only
            else "read"
            if is_read
            else "available"
        )
        if declared_name not in seen:
            seen[declared_name] = SkillSourceView(
                name=declared_name,
                scope=scope,
                status=status,
                audience=audience,
                path=rel_path,
                size=len(raw),
                sha256=digest,
                pinned=is_pinned,
                read=is_read and not operator_only,
                operator_only=operator_only,
            )


def discover_skill_sources(
    workspace: Path | None,
    *,
    pinned: Sequence[str],
    guides_view: Sequence[Mapping[str, Any]] | None,
    available_bundled: Sequence[str],
    operator_bundled: Sequence[str],
) -> tuple[SkillSourceView, ...]:
    """Discover effective skills with scope (`workspace` > `user` > `bundled`) and SHA-256 digest."""
    pinned_set = frozenset(pinned)
    operator_set = frozenset(operator_bundled)
    read_guides = frozenset(
        str(g.get("name"))
        for g in guides_view or ()
        if g.get("read") is True and _in_guide_index(g)
    )
    seen: dict[str, SkillSourceView] = {}

    # 1. Workspace-scoped skills (highest precedence, freshly read from disk).
    if workspace is not None:
        for rel_dir in _WORKSPACE_SKILL_DIRS:
            _scan_skill_dir(
                workspace / rel_dir,
                scope="workspace",
                workspace=workspace,
                pinned_set=pinned_set,
                read_guides=read_guides,
                seen=seen,
            )

    # 2. User-scoped skills (`<synth_code_home>/skills/` + downloaded user skills/packs).
    _scan_skill_dir(
        _synth_code_home() / "skills",
        scope="user",
        workspace=None,
        pinned_set=pinned_set,
        read_guides=read_guides,
        seen=seen,
    )
    try:
        user_downloaded_skills = downloaded_skills.names()
    except (DownloadRefused, OSError):
        user_downloaded_skills = ()
    for name in user_downloaded_skills:
        if name in seen:
            continue
        try:
            body = downloaded_skills.read(name)
            raw = body.encode("utf-8")
            digest = hashlib.sha256(raw).hexdigest()
            audience = skills.guide_audience(body) or "undeclared"
            operator_only = audience != "agent"
            is_pinned = name in pinned_set
            is_read = name in read_guides
            status = (
                "pinned"
                if is_pinned
                else "operator_only"
                if operator_only
                else "read"
                if is_read
                else "available"
            )
            seen[name] = SkillSourceView(
                name=name,
                scope="user",
                status=status,
                audience=audience,
                path=f"~/.synth-code/downloaded-skills/{name}.json",
                size=len(raw),
                sha256=digest,
                pinned=is_pinned,
                read=is_read and not operator_only,
                operator_only=operator_only,
            )
        except (DownloadRefused, OSError, ValueError) as exc:
            seen[name] = SkillSourceView(
                name=name,
                scope="user",
                status="unreadable",
                audience="undeclared",
                error=redact_text(str(exc)),
            )

    try:
        user_downloaded_packs = downloaded_packs.installed()
    except (DownloadRefused, OSError):
        user_downloaded_packs = ()
    for name in user_downloaded_packs:
        if name in seen:
            continue
        try:
            body = downloaded_packs.load(name).skill
            raw = body.encode("utf-8")
            digest = hashlib.sha256(raw).hexdigest()
            audience = skills.guide_audience(body) or "operator"
            operator_only = audience != "agent"
            is_pinned = name in pinned_set
            status = "pinned" if is_pinned else ("operator_only" if operator_only else "available")
            seen[name] = SkillSourceView(
                name=name,
                scope="user",
                status=status,
                audience=audience,
                path=f"~/.synth-code/downloaded-packs/{name}.json",
                size=len(raw),
                sha256=digest,
                pinned=is_pinned,
                read=False,
                operator_only=operator_only,
            )
        except (DownloadRefused, OSError, ValueError) as exc:
            seen[name] = SkillSourceView(
                name=name,
                scope="user",
                status="unreadable",
                audience="undeclared",
                error=redact_text(str(exc)),
            )

    # 3. Bundled skills (never spawn external subprocesses like `rex skill show`).
    for name in available_bundled:
        if name in seen:
            continue
        is_pinned = name in pinned_set
        is_read = name in read_guides
        operator_only = name in operator_set
        digest: str | None = None
        size: int | None = None
        audience = "operator" if operator_only else "agent"
        if name != "rex":
            try:
                body = skills.guide(name)
                raw = body.encode("utf-8")
                digest = hashlib.sha256(raw).hexdigest()
                size = len(raw)
                parsed_audience = skills.guide_audience(body)
                if parsed_audience is not None:
                    audience = parsed_audience
            except (DownloadRefused, EditionUnavailable, OSError, ValueError):
                digest = None
        status = (
            "pinned"
            if is_pinned
            else "operator_only"
            if operator_only
            else "read"
            if is_read
            else "available"
        )
        seen[name] = SkillSourceView(
            name=name,
            scope="bundled",
            status=status,
            audience=audience,
            path=f"bundled:{name}",
            size=size,
            sha256=digest,
            pinned=is_pinned,
            read=is_read and not operator_only,
            operator_only=operator_only,
        )

    scope_rank = {"workspace": 0, "user": 1, "bundled": 2}
    return tuple(sorted(seen.values(), key=lambda item: (scope_rank[item.scope], item.name)))


def _workspace_scope_key(workspace: Path | None) -> str:
    if workspace is None:
        return "global"
    if feature_available(Feature.MEMORY):
        from .memory.paths import RepoKey

        return RepoKey.for_repo(workspace).value
    resolved = workspace.expanduser().resolve()
    digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:SHORT_DIGEST_CHARS]
    base = re.sub(r"[^a-z0-9_-]+", "-", resolved.name.lower()).strip("-") or "repo"
    return f"{base}-{digest}"


def gather_memory_transparency(
    workspace: Path | None,
    view: Mapping[str, Any],
    *,
    workspace_toml: Mapping[str, Any] | None = None,
) -> MemoryTransparencyView:
    """Gather workspace-scoped memory and research-record status, counts, and budget usage."""
    scope_key = _workspace_scope_key(workspace)
    if not feature_available(Feature.MEMORY):
        return MemoryTransparencyView(
            enabled=False,
            opt_in_status="edition_unavailable",
            workspace_scope=scope_key,
            research_record=ResearchRecordStatusView(available=False),
        )

    # Check explicit opt-in / opt-out settings in active profile, workspace profile, or synth-code.toml.
    session_profile = view.get("profile") if isinstance(view.get("profile"), Mapping) else {}
    ws_profile, _, _ = _read_workspace_profile(workspace)
    mem_toml = (
        workspace_toml.get("memory")
        if isinstance(workspace_toml, Mapping) and isinstance(workspace_toml.get("memory"), Mapping)
        else {}
    )
    explicit_flag: bool | None = None
    if isinstance(session_profile.get("memory"), bool):
        explicit_flag = session_profile["memory"]
    elif isinstance((ws_profile or {}).get("memory"), bool):
        explicit_flag = (ws_profile or {})["memory"]
    elif isinstance(mem_toml.get("enabled"), bool):
        explicit_flag = mem_toml["enabled"]

    if explicit_flag is False:
        return MemoryTransparencyView(
            enabled=False,
            opt_in_status="disabled",
            workspace_scope=scope_key,
            research_record=ResearchRecordStatusView(available=False),
        )

    from .memory.index import INDEX_FILE, store_names
    from .memory.paths import memory_home

    home = memory_home(workspace)
    index_file = home.root / INDEX_FILE
    index_exists = index_file.is_file()
    index_bytes: int | None = None
    index_sha256: str | None = None
    if index_exists:
        try:
            raw_index = index_file.read_bytes()
            index_bytes = len(raw_index)
            index_sha256 = hashlib.sha256(raw_index).hexdigest()
        except OSError:
            index_bytes = None
    core_docs = [doc for doc in view.get("context_docs") or () if doc.get("role") == "core"]
    index_loaded = any(
        doc.get("kind") == "memory_index" and doc.get("state") == "used" for doc in core_docs
    )
    stores = tuple(str(name) for name in store_names(home))

    # Research record: strictly scoped to this workspace's RepoKey directory (zero cross-project leakage).
    from .research_record import (
        DEFAULT_QUERY_BYTES,
        DEFAULT_QUERY_RESULTS,
        ResearchRecordError,
        ResearchRecordStore,
        default_record_dir,
    )

    record_status = ResearchRecordStatusView(available=True, budget_bytes=DEFAULT_QUERY_BYTES)
    if workspace is not None:
        record_dir = default_record_dir(workspace)
        if record_dir.is_dir() and (record_dir / "records.jsonl").is_file():
            try:
                store = ResearchRecordStore(record_dir)
                result = store.query_record(
                    limit=DEFAULT_QUERY_RESULTS,
                    max_bytes=DEFAULT_QUERY_BYTES,
                )
                omitted_total = (
                    result.omitted_by_limit
                    + result.omitted_by_budget
                    + result.superseded_count
                    + result.withdrawn_count
                )
                record_status = ResearchRecordStatusView(
                    available=True,
                    active_entries=result.active_count,
                    selected_entries=len(result.matches),
                    omitted_entries=omitted_total,
                    omitted_by_budget=result.omitted_by_budget,
                    omitted_by_limit=result.omitted_by_limit,
                    superseded_entries=result.superseded_count,
                    withdrawn_entries=result.withdrawn_count,
                    used_bytes=result.bytes_used,
                    budget_bytes=DEFAULT_QUERY_BYTES,
                    estimated_tokens=_estimate_tokens(result.bytes_used) or 0,
                    log_sha256=result.log_sha256,
                )
            except (ResearchRecordError, OSError) as exc:
                record_status = ResearchRecordStatusView(
                    available=True,
                    budget_bytes=DEFAULT_QUERY_BYTES,
                    error=redact_text(str(exc)),
                )

    opt_in_status = "opt_in" if explicit_flag is True else "enabled"
    return MemoryTransparencyView(
        enabled=True,
        opt_in_status=opt_in_status,
        workspace_scope=home.repo_key.value if home.repo_key is not None else "global",
        index_path=_home_relative(index_file),
        index_exists=index_exists,
        index_bytes=index_bytes,
        index_budget_bytes=LIMITS.memory_index_bytes_max,
        index_estimated_tokens=_estimate_tokens(index_bytes),
        index_sha256=index_sha256,
        index_loaded_in_core=index_loaded,
        stores=stores,
        research_record=record_status,
    )


def plugin_tier(
    name: str,
    raw_plugin: Mapping[str, Any] | None = None,
    *,
    downloaded: frozenset[str] = frozenset(),
) -> str:
    """Classify a plugin or integration into `standard`, `experimental`, `downloaded`, or `integration`."""
    if raw_plugin is not None and (
        raw_plugin.get("experimental") is True or raw_plugin.get("tier") == "experimental"
    ):
        return "experimental"
    if name in _EXPERIMENTAL_PACKS:
        return "experimental"
    if name in downloaded:
        return "downloaded"
    if raw_plugin is None:
        return "integration"
    return "standard"


def is_plugin_enabled(state: str) -> bool:
    return state in _ENABLED_PLUGIN_STATES


def gather_mcp_servers(
    workspace: Path | None,
    *,
    workspace_toml: Mapping[str, Any] | None = None,
) -> tuple[McpServerView, ...]:
    """Gather configured MCP servers (names, workspace enablement, roles; zero secrets)."""
    ws_servers: dict[str, tuple[bool, tuple[str, ...]]] = {}
    if isinstance(workspace_toml, Mapping):
        mcp_table = workspace_toml.get("mcp")
        servers_table = mcp_table.get("servers") if isinstance(mcp_table, Mapping) else None
        if isinstance(servers_table, Mapping):
            for server_id, spec in servers_table.items():
                if not isinstance(server_id, str):
                    continue
                enabled = True
                roles: tuple[str, ...] = ()
                if isinstance(spec, Mapping):
                    if spec.get("enabled") is False:
                        enabled = False
                    raw_roles = spec.get("roles")
                    if isinstance(raw_roles, list):
                        roles = tuple(redact_text(str(r)) for r in raw_roles if isinstance(r, str))
                ws_servers[server_id] = (enabled, roles)

    user_servers: dict[str, str | None] = {}
    trusted_map: dict[str, bool] = {}
    if feature_available(Feature.MCP):
        mcp_root = _synth_code_home() / "mcp"
        servers_dir = mcp_root / "servers"
        if servers_dir.is_dir() and not servers_dir.is_symlink():
            try:
                from .mcp_host import registry, trust
                from .mcp_host.refusal import McpRefusal

                home = registry.Home(root=mcp_root)
                for toml_path in sorted(servers_dir.glob("*.toml")):
                    if toml_path.is_symlink() or not toml_path.is_file():
                        continue
                    try:
                        server = registry.load(home, toml_path.stem)
                    except (McpRefusal, OSError, ValueError):
                        continue
                    user_servers[server.id] = server.transport
                    ws_entry = ws_servers.get(server.id)
                    if workspace is not None and ws_entry is not None and ws_entry[0]:
                        try:
                            trusted_map[server.id] = bool(trust.is_trusted(home, workspace, server))
                        except (McpRefusal, OSError):
                            trusted_map[server.id] = False
            except (ImportError, OSError):
                user_servers = {}

    all_ids = sorted(set(ws_servers) | set(user_servers))
    rows: list[McpServerView] = []
    for server_id in all_ids:
        ws_entry = ws_servers.get(server_id)
        in_ws = ws_entry is not None
        in_user = server_id in user_servers
        ws_enabled = ws_entry[0] if ws_entry is not None else False
        roles = ws_entry[1] if ws_entry is not None else ()
        source = "workspace+user" if (in_ws and in_user) else ("workspace" if in_ws else "user")
        rows.append(
            McpServerView(
                name=redact_text(server_id),
                enabled=ws_enabled,
                trusted=trusted_map.get(server_id) if ws_enabled else None,
                roles=roles,
                source=source,
                transport=user_servers.get(server_id),
            )
        )
    return tuple(rows)


def _role_label(role: str) -> str:
    return {
        "core": "Core",
        "side": "Side",
        "advisor": "Advisor",
        "manager": "Manager",
        "visualizer": "Visualizer",
    }.get(role) or code_label(role)


def _load_user_side_bindings() -> dict[str, Any]:
    try:
        from .side_model_bindings import (
            SideAgentsPreferenceError,
            load_side_model_bindings,
        )

        return {
            binding.scope.storage_key: binding
            for binding in load_side_model_bindings(_synth_code_home())
        }
    except (SideAgentsPreferenceError, OSError):
        return {}


def gather_roles_summary(
    workspace: Path | None,
    view: Mapping[str, Any],
    core_model: str,
    *,
    workspace_toml: Mapping[str, Any] | None = None,
    workspace_toml_path: str | None = None,
    workspace_toml_sha256: str | None = None,
) -> RolesSummaryView:
    """Gather effective role profiles and strictly redacted model bindings."""
    ws_profile, ws_profile_path, ws_profile_sha256 = _read_workspace_profile(workspace)
    session_profile = view.get("profile") if isinstance(view.get("profile"), Mapping) else None
    effective_profile: Mapping[str, Any] = (
        session_profile if session_profile is not None else (ws_profile or {})
    )
    if ws_profile is not None:
        profile_source = "workspace"
    elif session_profile is not None:
        profile_source = "session"
    else:
        profile_source = "default"

    temper_roles: Mapping[str, Any] = {}
    if isinstance(workspace_toml, Mapping):
        temper = workspace_toml.get("temper")
        roles_tbl = temper.get("roles") if isinstance(temper, Mapping) else None
        if isinstance(roles_tbl, Mapping):
            temper_roles = roles_tbl

    side_agents_by_name: dict[str, Mapping[str, Any]] = {
        str(agent["name"]): agent
        for agent in view.get("side_agents") or ()
        if isinstance(agent, Mapping) and agent.get("name")
    }
    docs_by_role: dict[str, list[Mapping[str, Any]]] = {}
    for doc in view.get("context_docs") or ():
        if isinstance(doc, Mapping) and doc.get("role"):
            docs_by_role.setdefault(str(doc["role"]), []).append(doc)

    user_side_bindings = _load_user_side_bindings()

    # Core role binding and provenance.
    core_binding_raw = core_model if core_model and core_model != "unconfigured" else effective_profile.get("core")
    core_binding = _format_binding(core_binding_raw)
    core_toml = temper_roles.get("core") if isinstance(temper_roles.get("core"), Mapping) else {}
    core_doc: str | None = None
    for doc in docs_by_role.get("core", ()):
        if doc.get("kind") == "role_doc" and doc.get("state") == "used" and doc.get("path"):
            core_doc = redact_text(str(doc["path"]))
            break
    if core_doc is None and isinstance(core_toml.get("context_doc"), str):
        core_doc = redact_text(core_toml["context_doc"])
    core_effort = (
        redact_text(str(core_toml["effort"]))
        if isinstance(core_toml.get("effort"), str)
        else (
            redact_text(str(effective_profile["core_effort"]))
            if isinstance(effective_profile.get("core_effort"), str)
            else None
        )
    )
    core_customized = bool(core_toml) or (ws_profile is not None and "core" in ws_profile)
    core_override_sha = workspace_toml_sha256 if core_toml else (ws_profile_sha256 if core_customized else None)
    roles: list[RoleProfileView] = [
        RoleProfileView(
            role="core",
            label="Core",
            enabled=True,
            binding=core_binding,
            effort=core_effort,
            context_doc=core_doc,
            source="workspace" if core_customized else ("session" if session_profile is not None else "default"),
            override_sha256=core_override_sha,
        )
    ]

    # Collect side / custom roles from runtime view, workspace synth-code.toml, profile, and side model bindings.
    profile_roles = effective_profile.get("roles") if isinstance(effective_profile.get("roles"), Mapping) else {}
    ws_profile_roles = (ws_profile or {}).get("roles") if isinstance((ws_profile or {}).get("roles"), Mapping) else {}
    ordered_side_names: list[str] = []
    for candidate in (
        *_STANDARD_SIDE_ROLES,
        *side_agents_by_name.keys(),
        *(k for k in temper_roles if k not in ("core", "subagent")),
        *(k for k in profile_roles if k not in ("core", "subagent")),
        *(k for k in ws_profile_roles if k not in ("core", "subagent")),
        *(k for k in user_side_bindings if k != "side"),
    ):
        if candidate not in ordered_side_names and (
            candidate in side_agents_by_name
            or candidate in temper_roles
            or candidate in profile_roles
            or candidate in ws_profile_roles
            or candidate in user_side_bindings
        ):
            ordered_side_names.append(candidate)

    side_default_raw = effective_profile.get("side")
    side_default_binding = _format_binding(side_default_raw)
    side_all_user = user_side_bindings.get("side")

    for name in ordered_side_names:
        runtime_cfg = side_agents_by_name.get(name, {})
        toml_cfg = temper_roles.get(name) if isinstance(temper_roles.get(name), Mapping) else {}
        prof_cfg = profile_roles.get(name) if isinstance(profile_roles.get(name), Mapping) else {}
        ws_prof_cfg = ws_profile_roles.get(name) if isinstance(ws_profile_roles.get(name), Mapping) else {}
        user_binding = user_side_bindings.get(name) or side_all_user

        enabled = True
        if isinstance(toml_cfg.get("enabled"), bool):
            enabled = toml_cfg["enabled"]
        elif isinstance(prof_cfg.get("enabled"), bool):
            enabled = prof_cfg["enabled"]
        elif runtime_cfg.get("enabled") is False or (
            name == "advisor" and effective_profile.get("advisor") is False
        ):
            enabled = False

        # Binding precedence: workspace role override -> profile role override -> user side binding -> side default.
        binding_source = "default"
        if "model" in toml_cfg or "provider" in toml_cfg or "binding" in toml_cfg:
            binding_str = _format_binding(toml_cfg.get("binding") or toml_cfg)
            binding_source = "workspace"
        elif ws_prof_cfg and ("model" in ws_prof_cfg or "provider" in ws_prof_cfg or "binding" in ws_prof_cfg):
            binding_str = _format_binding(ws_prof_cfg.get("binding") or ws_prof_cfg)
            binding_source = "workspace"
        elif prof_cfg and ("model" in prof_cfg or "provider" in prof_cfg or "binding" in prof_cfg):
            binding_str = _format_binding(prof_cfg.get("binding") or prof_cfg)
            binding_source = "session"
        elif user_binding is not None:
            binding_str = _format_binding(
                {
                    "provider": getattr(user_binding, "provider", None),
                    "model": getattr(user_binding, "model", None),
                    "effort": getattr(user_binding, "effort", None),
                }
            )
            binding_source = "user"
        else:
            binding_str = side_default_binding
            binding_source = "workspace" if (ws_profile is not None and "side" in ws_profile) else (
                "session" if session_profile is not None and "side" in session_profile else "default"
            )

        effort_raw = (
            toml_cfg.get("effort")
            or ws_prof_cfg.get("effort")
            or prof_cfg.get("effort")
            or runtime_cfg.get("effort")
            or (getattr(user_binding, "effort", None) if user_binding is not None else None)
        )
        effort = redact_text(str(effort_raw)) if isinstance(effort_raw, str) and effort_raw.strip() else None

        doc_raw = toml_cfg.get("context_doc") or ws_prof_cfg.get("context_doc") or runtime_cfg.get("context_doc")
        if doc_raw is None:
            for doc in docs_by_role.get(name, ()):
                if doc.get("kind") == "role_doc" and doc.get("state") == "used" and doc.get("path"):
                    doc_raw = doc["path"]
                    break
        context_doc = redact_text(str(doc_raw)) if isinstance(doc_raw, str) and doc_raw.strip() else None

        ws_overridden = bool(toml_cfg) or bool(ws_prof_cfg)
        effective_source = "workspace" if ws_overridden else binding_source
        override_sha = workspace_toml_sha256 if toml_cfg else (ws_profile_sha256 if ws_prof_cfg else None)
        roles.append(
            RoleProfileView(
                role=redact_text(name),
                label=_role_label(redact_text(name)),
                enabled=enabled,
                binding=binding_str,
                effort=effort,
                context_doc=context_doc,
                source=effective_source,
                override_sha256=override_sha,
            )
        )

    if not ordered_side_names and side_default_raw is not None:
        roles.append(
            RoleProfileView(
                role="side",
                label="Side",
                enabled=effective_profile.get("advisor") is not False,
                binding=side_default_binding,
                source="workspace" if (ws_profile is not None and "side" in ws_profile) else "session",
                override_sha256=ws_profile_sha256 if (ws_profile is not None and "side" in ws_profile) else None,
            )
        )

    return RolesSummaryView(
        profile_source=profile_source,
        profile_path=ws_profile_path,
        profile_sha256=ws_profile_sha256,
        temper_config_path=workspace_toml_path,
        temper_config_sha256=workspace_toml_sha256,
        roles=tuple(roles),
    )
