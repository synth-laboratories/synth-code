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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from . import downloaded_packs, downloaded_skills, project_file, skills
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
    "read_role_settings",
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
    # Whose copy the last turn read, as the runtime recorded it; None before a turn read one.
    context_doc_origin: str | None = None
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
            "context_doc_origin": self.context_doc_origin,
            "source": self.source,
            "override_sha256": self.override_sha256,
            "override_sha256_short": self.override_sha256_short,
        }


@dataclass(frozen=True, slots=True)
class RoleSettings:
    """The `[temper.roles]` tables the person set, and the file they are in."""

    roles: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    path: str | None = None
    sha256: str | None = None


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


def read_workspace_toml(workspace: Path | None) -> tuple[dict[str, Any], str | None, str | None]:
    """Read `<workspace>/synth-code.toml` freshly from disk.

    Returns `(parsed_mapping, relative_path, sha256_hex)`. Malformed or missing files return
    empty mapping so `/context` never crashes.
    """
    if workspace is None:
        return {}, None, None
    try:
        raw = project_file.read(workspace, _WORKSPACE_CONFIG, limit=_CONFIG_MAX_BYTES)
        if raw is None:
            return {}, None, None
        digest = hashlib.sha256(raw).hexdigest()
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        return {}, _WORKSPACE_CONFIG, None
    if not isinstance(parsed, dict):
        return {}, _WORKSPACE_CONFIG, digest
    return parsed, _WORKSPACE_CONFIG, digest


def read_role_settings(state: Path | None) -> RoleSettings:
    """The person's own role settings: `synth-code.toml` in the runtime's state folder.

    The runtime reads `[temper.roles]` there and nowhere else (`RoleTables::of` in
    `src/turn_context/docs.rs`); the same table in the opened folder has no effect.
    """
    if state is None:
        return RoleSettings()
    path = state / _WORKSPACE_CONFIG
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return RoleSettings()
    except OSError:
        return RoleSettings(path=_home_relative(path))
    digest = hashlib.sha256(raw).hexdigest()
    try:
        temper = tomllib.loads(raw.decode("utf-8")).get("temper")
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return RoleSettings(path=_home_relative(path), sha256=digest)
    roles = temper.get("roles") if isinstance(temper, dict) else None
    tables = {name: table for name, table in roles.items() if isinstance(table, dict)} if isinstance(roles, dict) else {}
    return RoleSettings(tables, _home_relative(path), digest)


def _read_workspace_profile(workspace: Path | None) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Read `<workspace>/.synth-code/profile.json` freshly from disk."""
    if workspace is None:
        return None, None, None
    if (workspace / _PROFILE_REL).is_symlink():
        return None, None, None
    try:
        raw = project_file.read(workspace, _PROFILE_REL, limit=_CONFIG_MAX_BYTES)
        if raw is None:
            return None, None, None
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
            raw = project_file.read(child, skill_file.name, limit=_SKILL_MAX_BYTES)
            if raw is None:
                continue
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

    # The opened folder has no say here: the runtime reads no memory setting from it.
    session_profile = view.get("profile") if isinstance(view.get("profile"), Mapping) else {}
    explicit_flag = session_profile.get("memory")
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
    settings: RoleSettings,
) -> RolesSummaryView:
    """The roles as the runtime reports them, with the file each one's settings come from."""
    ws_profile, ws_profile_path, ws_profile_sha256 = _read_workspace_profile(workspace)
    session_profile = view.get("profile") if isinstance(view.get("profile"), Mapping) else None
    # A session keeps the profile it was opened with; the folder's file is what the next one starts from.
    profile: Mapping[str, Any] = session_profile if session_profile is not None else (ws_profile or {})

    def profile_source(key: str) -> str:
        if ws_profile is not None and key in ws_profile and ws_profile[key] == profile.get(key):
            return "workspace"
        return "session" if session_profile is not None and key in session_profile else "default"

    reported: dict[str, Mapping[str, Any]] = {
        str(agent["name"]): agent
        for agent in view.get("side_agents") or ()
        if isinstance(agent, Mapping) and agent.get("name")
    }

    # Until a runtime reports its roles, the person's settings name the ones it will have.
    in_effect = reported if "side_agents" in view else settings.roles

    def role_view(role: str, *, enabled: bool, binding: str, effort: object, source: str) -> RoleProfileView:
        table = settings.roles.get(role)
        document, origin = _role_document(view, role, in_effect.get(role, table or {}))
        return RoleProfileView(
            role=redact_text(role),
            label="Core" if role == "core" else _role_label(redact_text(role)),
            enabled=enabled,
            binding=binding,
            effort=redact_text(effort) if isinstance(effort, str) and effort.strip() else None,
            context_doc=document,
            context_doc_origin=origin,
            source="settings" if table else source,
            override_sha256=settings.sha256 if table else (ws_profile_sha256 if source == "workspace" else None),
        )

    core_binding = core_model if core_model and core_model != "unconfigured" else profile.get("core")
    roles = [role_view(
        "core", enabled=True, binding=_format_binding(core_binding), effort=None, source=profile_source("core"),
    )]

    bindings = _load_user_side_bindings()
    names = dict.fromkeys(name for name in _STANDARD_SIDE_ROLES if name in in_effect or name in bindings)
    names.update(dict.fromkeys(name for name in (*in_effect, *bindings) if name not in ("core", "subagent", "side")))
    for name in names:
        agent = in_effect.get(name, {})
        binding = bindings.get(name) or bindings.get("side")
        off = agent.get("enabled") is False or (name == "advisor" and profile.get("advisor") is False)
        roles.append(role_view(
            name,
            enabled=not off,
            binding=_format_binding(
                profile.get("side") if binding is None
                else {"provider": binding.provider, "model": binding.model, "effort": binding.effort}
            ),
            effort=agent.get("effort") or (binding.effort if binding is not None else None),
            source=profile_source("side") if binding is None else "user",
        ))
    if not names and profile.get("side") is not None:
        roles.append(role_view(
            "side", enabled=profile.get("advisor") is not False, binding=_format_binding(profile["side"]),
            effort=None, source=profile_source("side"),
        ))

    return RolesSummaryView(
        profile_source=profile_source("core"),
        profile_path=ws_profile_path,
        profile_sha256=ws_profile_sha256,
        temper_config_path=settings.path,
        temper_config_sha256=settings.sha256,
        roles=tuple(roles),
    )


def _role_document(
    view: Mapping[str, Any], role: str, settings: Mapping[str, Any]
) -> tuple[str | None, str | None]:
    """The document the role's last turn read and whose copy it was, else the one its settings name."""
    for doc in view.get("context_docs") or ():
        if not isinstance(doc, Mapping) or doc.get("role") != role or doc.get("kind") != "role_doc":
            continue
        if doc.get("state") == "used" and doc.get("path"):
            origin = doc.get("origin")
            return redact_text(str(doc["path"])), redact_text(origin) if isinstance(origin, str) else None
    named = settings.get("context_doc")
    return (redact_text(named) if isinstance(named, str) and named.strip() else None), None
