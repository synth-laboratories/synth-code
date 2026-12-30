"""Provider step hooks: capability resolution, code mode and the project context block.

The adapter is a new process for every step, so nothing kept here reaches the next step. Effort
changes belong to the runtime (`src/effort_policy.rs`). Reasoning items and async tool results
would have to travel in the step receipt and the journal, and neither carries them today.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agent_accounts import Connection, by_provider
from .budgeted_recall import BudgetedRecallStore, RecallSelection
from .interaction_preferences import (
    EffectivePreference,
    PreferenceStore,
    preferences_path,
)
from .limits import LIMITS
from .memory_labels import preference_label, source_label, value_label
from .model_capabilities import (
    AdapterSupport,
    CodeModeSupport,
    ExecutionMode,
    ObservedWireSupport,
    ResolvedModelCapabilities,
    RoleModelPermissions,
    TransportKind,
    resolve_model_capabilities,
)
from .model_catalog import CatalogOrigin, ModelCatalogEntry
from .model_runtime.catalog_cache import CatalogOrigin as CacheOrigin
from .model_runtime.catalog_cache import CatalogSnapshot
from .preference_migration import open_store
from .provider_discovery.adapter_types import catalog_entry_from_snapshot_entry
from .redact import redact as redact_text

__all__ = [
    "ProjectContextConfig",
    "ProviderStepRuntimeHooks",
    "ResolvedProjectContext",
    "StepPreparationResult",
    "resolve_dynamic_catalog_entries",
    "resolve_project_context",
    "workspace_project_id",
]

_PROJECT_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_QUERY_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+")
_PROJECT_CONTEXT_BLOCK_RE = re.compile(r"(?:\n\n)?\[Project Context:[^\n]*\][\s\S]*?\[/Project Context\]")
_DEFAULT_RECALL_SOURCES: tuple[str, ...] = ("owner", "local")

def _synth_code_home() -> Path:
    explicit = os.environ.get("SYNTH_CODE_HOME")
    return Path(explicit).expanduser() if explicit and explicit.strip() else Path.home() / ".synth-code"


def workspace_project_id(workspace: Path | str) -> str:
    """Canonical per-workspace project ID matching `memory.paths.RepoKey.for_repo`."""
    resolved = Path(workspace).expanduser().resolve()
    prefix_bytes = 6  # 12 lowercase hex chars, matching memory/paths.py RepoKey
    digest = hashlib.sha256(str(resolved).encode("utf-8")).digest()[:prefix_bytes].hex()
    base = _PROJECT_SLUG_RE.sub("-", resolved.name.lower()).strip("-") or "repo"
    return f"{base}-{digest}"


def _sanitize_inline(text: str) -> str:
    cleaned, _ = redact_text(text)
    single_line = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())
    return single_line.replace("[/Project Context]", "[/project context]")


def _extract_request_query_tokens(request: Mapping[str, Any], explicit_query: str) -> tuple[str, ...]:
    parts: list[str] = [explicit_query] if explicit_query.strip() else []
    items = request.get("input")
    if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
        for item in items:
            if isinstance(item, Mapping) and item.get("type") == "message" and item.get("role") == "user":
                content = item.get("content")
                if isinstance(content, str) and content.strip():
                    parts.append(content)
    context = request.get("context")
    if isinstance(context, str) and context.strip():
        parts.append(context)
    min_token_len = 2
    return tuple(dict.fromkeys(tok for tok in _QUERY_TOKEN_RE.findall(" ".join(parts).lower()) if len(tok) >= min_token_len))


@dataclass(frozen=True, slots=True)
class ProjectContextConfig:
    """Project-scoped preference and budgeted recall binding for live model steps."""

    project_id: str | None = None
    workspace: Path | None = None
    preference_store: PreferenceStore | None = None
    preference_store_path: Path | None = None
    recall_store: BudgetedRecallStore | None = None
    recall_store_path: Path | None = None
    recall_sources: tuple[str, ...] = _DEFAULT_RECALL_SOURCES
    recall_task_tags: tuple[str, ...] = ()
    recall_query: str = ""
    recall_version_tag: str = ""
    recall_policy_hash: str = "default"
    recall_max_bytes: int = LIMITS.memory_index_bytes_max
    recall_max_tokens: int = LIMITS.memory_index_bytes_max // 4


@dataclass(frozen=True, slots=True)
class ResolvedProjectContext:
    """Resolved project preferences and scoped memory recall injected into model context."""

    project_id: str
    preferences: Mapping[str, EffectivePreference]
    recall_opt_in: bool
    recall_selection: RecallSelection | None
    rendered_block: str


def _render_project_context_block(
    *,
    project_id: str,
    preferences: Mapping[str, EffectivePreference],
    recall_opt_in: bool,
    recall_selection: RecallSelection | None,
    max_bytes: int,
    max_tokens: int,
) -> str:
    lines: list[str] = [
        f"[Project Context: {_sanitize_inline(project_id)}]",
        "Interaction preferences (presentation only; never overrides approvals, permissions, spend, or routing):",
    ]
    for key in sorted(preferences):
        eff = preferences[key]
        lines.append(f"- {preference_label(key)}: {value_label(eff.value)} ({source_label(eff)})")
    if not recall_opt_in or recall_selection is None:
        lines.append("Scoped project memory recall: disabled (opt_in=false)")
    elif not recall_selection.selected:
        lines.append(
            f"Scoped project memory recall: none (opt_in=true, omitted={recall_selection.omitted_count}, "
            f"cache_key={recall_selection.cache_key})"
        )
    else:
        lines.append(
            f"Scoped project memory recall (opt_in=true, bytes={recall_selection.bytes_used}/{max_bytes}, "
            f"tokens={recall_selection.tokens_used}/{max_tokens}, omitted={recall_selection.omitted_count}, "
            f"cache_key={recall_selection.cache_key}):"
        )
        for entry in recall_selection.selected:
            detail = f" | detail={_sanitize_inline(entry.optional_content)}" if entry.optional_content else ""
            lines.append(
                f"- [{entry.kind}] {_sanitize_inline(entry.entry_id)} "
                f"(source={_sanitize_inline(entry.source_id)}, evidence={_sanitize_inline(entry.evidence_ref)}, "
                f"receipt={_sanitize_inline(entry.audit_receipt_id)}): {_sanitize_inline(entry.summary)}{detail}"
            )
    lines.append("[/Project Context]")
    return "\n".join(lines)


def _inject_project_context_text(base: str, block: str) -> str:
    stripped = _PROJECT_CONTEXT_BLOCK_RE.sub("", base).rstrip()
    return f"{stripped}\n\n{block}" if stripped else block


def resolve_project_context(config: ProjectContextConfig, *, request: Mapping[str, Any] = {}) -> ResolvedProjectContext:
    """Resolve fresh project preferences and scoped memory recall for the active project."""
    pid = (
        config.project_id.strip()
        if isinstance(config.project_id, str) and config.project_id.strip()
        else (workspace_project_id(config.workspace) if config.workspace is not None else "")
    )
    if not pid or "\x00" in pid:
        raise ValueError("project_context requires a non-empty project_id or workspace")
    home = _synth_code_home()
    pref_store = (
        config.preference_store
        if config.preference_store is not None
        else open_store(config.preference_store_path or preferences_path())
    )
    resolved_prefs = pref_store.resolve_all(pid)
    recall_store = (
        config.recall_store
        if config.recall_store is not None
        else BudgetedRecallStore(config.recall_store_path or (home / "budgeted-recall.json"))
    )
    recall_opt_in = recall_store.is_workspace_opted_in(pid)
    recall_selection: RecallSelection | None = None
    if recall_opt_in:
        task_tags = tuple(dict.fromkeys([*config.recall_task_tags, *_extract_request_query_tokens(request, config.recall_query)]))
        task_id = config.recall_query.strip() or str(request.get("turn") or request.get("identity") or "turn")
        recall_selection = recall_store.select(
            workspace_id=pid, task_id=task_id, permitted_sources=config.recall_sources,
            max_bytes=config.recall_max_bytes, max_tokens=config.recall_max_tokens,
            task_tags=task_tags, version_tag=config.recall_version_tag,
            policy_hash=config.recall_policy_hash, recall_opt_in=recall_opt_in,
        )
    block = _render_project_context_block(
        project_id=pid, preferences=resolved_prefs,
        recall_opt_in=recall_opt_in, recall_selection=recall_selection,
        max_bytes=config.recall_max_bytes, max_tokens=config.recall_max_tokens,
    )
    return ResolvedProjectContext(
        project_id=pid, preferences=resolved_prefs,
        recall_opt_in=recall_opt_in, recall_selection=recall_selection, rendered_block=block,
    )


def _opt_path(raw: object) -> Path | None:
    return Path(raw) if isinstance(raw, (str, Path)) and str(raw).strip() else None


def _project_context_from_request(request: Mapping[str, Any]) -> ProjectContextConfig | None:
    raw = request.get("project_context")
    if isinstance(raw, ProjectContextConfig):
        return raw
    src: Mapping[str, Any] = raw if isinstance(raw, Mapping) else request
    pid = src.get("project_id").strip() if isinstance(src.get("project_id"), str) and src.get("project_id").strip() else None
    workspace = _opt_path(src.get("workspace"))
    if pid is None and workspace is None:
        return None
    raw_sources = src.get("recall_sources")
    recall_sources = (
        tuple(str(s).strip() for s in raw_sources if str(s).strip())
        if isinstance(raw_sources, Sequence) and not isinstance(raw_sources, (str, bytes))
        else _DEFAULT_RECALL_SOURCES
    )
    raw_tags = src.get("recall_task_tags")
    recall_task_tags = (
        tuple(str(t).strip() for t in raw_tags if str(t).strip())
        if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes))
        else ()
    )
    max_bytes = src["recall_max_bytes"] if type(src.get("recall_max_bytes")) is int else LIMITS.memory_index_bytes_max
    max_tokens = src["recall_max_tokens"] if type(src.get("recall_max_tokens")) is int else max_bytes // 4
    return ProjectContextConfig(
        project_id=pid, workspace=workspace,
        preference_store=src.get("preference_store") if isinstance(src.get("preference_store"), PreferenceStore) else None,
        preference_store_path=_opt_path(src.get("preference_store_path")),
        recall_store=src.get("recall_store") if isinstance(src.get("recall_store"), BudgetedRecallStore) else None,
        recall_store_path=_opt_path(src.get("recall_store_path")),
        recall_sources=recall_sources, recall_task_tags=recall_task_tags,
        recall_query=str(src.get("recall_query") or ""), recall_version_tag=str(src.get("recall_version_tag") or ""),
        recall_policy_hash=str(src.get("recall_policy_hash") or "default"),
        recall_max_bytes=max_bytes, recall_max_tokens=max_tokens,
    )


def _catalog_origin_from_snapshot(snapshot: CatalogSnapshot) -> CatalogOrigin:
    if snapshot.origin is CacheOrigin.LIVE:
        return CatalogOrigin.LIVE
    return CatalogOrigin.CACHED if snapshot.origin is CacheOrigin.CACHED else CatalogOrigin.BUNDLED


def resolve_dynamic_catalog_entries(snapshot: CatalogSnapshot) -> tuple[ModelCatalogEntry, ...]:
    """Convert a live/cached `CatalogSnapshot` into validated `ModelCatalogEntry` items."""
    return tuple(catalog_entry_from_snapshot_entry(item, snapshot=snapshot) for item in snapshot.models)


def _transport_for_provider(provider_id: str) -> TransportKind:
    if provider_id == "chatgpt-subscription":
        return TransportKind.CHATGPT_CODEX_RESPONSES
    account = by_provider(provider_id)
    if account is not None and account.connection is Connection.API_KEY:
        return TransportKind.OPENAI_CHAT_COMPLETIONS
    return TransportKind.SHOAL_STEP_V3 if provider_id == "inkling-2-mini" else TransportKind.OPENAI_RESPONSES


@dataclass(frozen=True, slots=True)
class NextTurnInput:
    operations: tuple[str, ...]
    text: str


@dataclass(frozen=True, slots=True)
class StepPreparationResult:
    """Prepared step request alongside active runtime decisions for observability and tests."""

    request: dict[str, Any]
    resolved_capabilities: ResolvedModelCapabilities | None = None
    code_mode_enabled: bool = False
    project_context: ResolvedProjectContext | None = None
    next_turn_operations: tuple[str, ...] = ()


def session_events(config: ProjectContextConfig | None) -> Callable[[str], NextTurnInput] | None:
    """Only the adapter working directory may select an owner file."""
    workspace = Path.cwd().resolve()
    if config is not None and (
        (config.workspace is not None and config.workspace.resolve() != workspace)
        or (config.project_id is not None and config.project_id != workspace_project_id(workspace))
    ):
        return None

    def collect(identity: str) -> NextTurnInput:
        if identity.startswith("research/") or identity.count("/") != 2:
            return NextTurnInput((), "")
        if not (_synth_code_home() / "core-events").is_dir():
            return NextTurnInput((), "")
        from .plugin_events.core_turn import collect_turn

        return collect_turn(workspace, identity)

    return collect


class ProviderStepRuntimeHooks:
    """Stateful per-session runtime hooks invoked around `provider.infer_shoal_step`."""

    def __init__(
        self,
        *,
        catalog_snapshot: CatalogSnapshot | None = None,
        adapter_support: AdapterSupport | None = None,
        role_permissions: RoleModelPermissions | None = None,
        observed_wire_support: ObservedWireSupport | None = None,
        account_id: str | None = None,
        execution_mode: ExecutionMode = ExecutionMode.STANDARD,
        project_context: ProjectContextConfig | None = None,
        next_turn: Callable[[str], tuple[str, ...] | NextTurnInput] | None = None,
    ) -> None:
        self._catalog_snapshot = catalog_snapshot
        self._adapter_support = adapter_support
        self._role_permissions = role_permissions
        self._observed_wire_support = observed_wire_support
        self._account_id = account_id
        self._execution_mode = execution_mode
        self._project_context = project_context
        self._next_turn = next_turn
        self._resolved_capabilities: ResolvedModelCapabilities | None = None
        self._last_preparation: StepPreparationResult | None = None

    @classmethod
    def from_request(cls, request: Mapping[str, Any]) -> ProviderStepRuntimeHooks:
        """Create lightweight runtime hooks directly from a v3 step request frame."""
        snapshot = request.get("catalog_snapshot")
        resolved_snapshot = snapshot if isinstance(snapshot, CatalogSnapshot) else None
        account = request.get("account_id")
        account_id = account if isinstance(account, str) and account.strip() else None
        mode_raw = request.get("execution_mode")
        if isinstance(mode_raw, ExecutionMode):
            mode = mode_raw
        elif isinstance(mode_raw, str) and mode_raw in {m.value for m in ExecutionMode}:
            mode = ExecutionMode(mode_raw)
        else:
            mode = ExecutionMode.STANDARD
        project_ctx = _project_context_from_request(request)
        return cls(
            next_turn=session_events(project_ctx),
            catalog_snapshot=resolved_snapshot,
            account_id=account_id,
            execution_mode=mode,
            project_context=project_ctx,
        )

    @property
    def resolved_capabilities(self) -> ResolvedModelCapabilities | None:
        return self._resolved_capabilities

    @property
    def last_preparation(self) -> StepPreparationResult | None:
        return self._last_preparation

    def configure_catalog_snapshot(self, snapshot: CatalogSnapshot) -> None:
        """Attach or update a live/cached provider discovery catalog snapshot."""
        self._catalog_snapshot = snapshot

    def _resolve_capabilities(self, request: Mapping[str, Any]) -> ResolvedModelCapabilities | None:
        provider_id = str(request.get("provider") or "inkling-2-mini")
        model_raw = request.get("model")
        model_str = model_raw if isinstance(model_raw, str) and model_raw.strip() else None
        role = str(request.get("role") or "core")
        snapshot = self._catalog_snapshot
        if snapshot is None and isinstance(request.get("catalog_snapshot"), CatalogSnapshot):
            snapshot = request["catalog_snapshot"]
        if snapshot is None and self._adapter_support is None and self._observed_wire_support is None:
            return None
        entries: tuple[ModelCatalogEntry, ...] = ()
        origin, revision, account = CatalogOrigin.BUNDLED, "bundled", self._account_id
        if snapshot is not None:
            entries = resolve_dynamic_catalog_entries(snapshot)
            origin = _catalog_origin_from_snapshot(snapshot)
            revision = snapshot.catalog_revision
            if account is None:
                account = snapshot.partition.account_id
        transport = (
            self._adapter_support.transport
            if self._adapter_support is not None
            else _transport_for_provider(provider_id)
        )
        resolved = resolve_model_capabilities(
            account, provider_id, transport, revision, role, self._execution_mode,
            model_id=model_str, account_catalog=entries, catalog_origin=origin,
            adapter_support=self._adapter_support, role_permissions=self._role_permissions,
            observed_wire_support=self._observed_wire_support,
        )
        self._resolved_capabilities = resolved
        return resolved

    def prepare_request(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve capabilities and add the project context."""
        prepared = dict(request)
        resolved = self._resolve_capabilities(prepared)
        if resolved is not None and resolved.identity is not None and "model" not in prepared:
            prepared["model"] = resolved.identity.model_id

        code_mode_enabled = (
            resolved is not None
            and resolved.affordances.code_mode in {CodeModeSupport.PORTABLE, CodeModeSupport.NATIVE}
        )
        effective_project_cfg = (
            self._project_context
            if self._project_context is not None
            else _project_context_from_request(prepared)
        )
        resolved_project_ctx: ResolvedProjectContext | None = None
        if effective_project_cfg is not None:
            resolved_project_ctx = resolve_project_context(effective_project_cfg, request=prepared)
            if isinstance(prepared.get("instructions"), str):
                prepared["instructions"] = _inject_project_context_text(
                    prepared["instructions"],
                    resolved_project_ctx.rendered_block,
                )
            elif isinstance(prepared.get("context"), str):
                prepared["context"] = _inject_project_context_text(
                    prepared["context"],
                    resolved_project_ctx.rendered_block,
                )

        # Raw operation references stay local. Only a live host read can add user-level data.
        operations: tuple[str, ...] = ()
        if (
            self._next_turn is not None
            and prepared.get("kind") == "step" and prepared.get("role") == "core"
            and type(prepared.get("step")) is int and prepared["step"] == 0
            and isinstance(prepared.get("identity"), str)
            and not any(key in prepared for key in ("checkpoint_request", "budget_resend", "lab_package"))
            and isinstance(prepared.get("input"), list)
        ):
            delivery = self._next_turn(prepared["identity"])
            if isinstance(delivery, NextTurnInput):
                operations = delivery.operations
                if delivery.text:
                    event = {"type": "message", "role": "user", "content": delivery.text}
                    prepared["input"] = [event, *prepared["input"]]
            else:
                operations = delivery
        self._last_preparation = StepPreparationResult(
            request=prepared,
            resolved_capabilities=resolved,
            code_mode_enabled=code_mode_enabled,
            project_context=resolved_project_ctx,
            next_turn_operations=operations,
        )
        return prepared
