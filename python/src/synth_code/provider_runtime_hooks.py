"""Live provider step hooks wiring model_runtime (SUB-629..633) and provider_discovery (SUB-614)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .budgeted_recall import BudgetedRecallStore, RecallSelection
from .interaction_preferences import EffectivePreference, PreferenceStore
from .limits import LIMITS
from .memory_labels import preference_label, source_label, value_label
from .redact import redact as redact_text

from .model_capabilities import (
    AdapterSupport,
    CodeModeSupport,
    ExecutionMode,
    InterleavedReasoningSupport,
    ObservedWireSupport,
    ResolvedModelCapabilities,
    RoleModelPermissions,
    TransportKind,
    resolve_model_capabilities,
)
from .model_catalog import CatalogOrigin, ModelCatalogEntry, SupportState
from .model_runtime.async_tools import (
    AsyncToolCoordinator,
    AsyncToolRouteCapabilities,
    AsyncToolSpec,
    AsyncToolStateStore,
    ProviderExecutionMode,
)
from .model_runtime.catalog_cache import CatalogOrigin as CacheOrigin
from .model_runtime.catalog_cache import CatalogSnapshot
from .model_runtime.code_mode import (
    ApprovalDecision,
    CodeModeBudgets,
    GrantDecision,
    PortableCodeModeExecutor,
    ToolRiskClass,
)
from .model_runtime.interleaved_reasoning import (
    InterleavedReasoningStore,
    ReasoningContextKind,
    ReasoningScope,
    build_encrypted_reasoning_params,
)
from .model_runtime.reasoning_policy import (
    EffortChangeDecision,
    EffortChangeDisposition,
    ReasoningBinding,
    ReasoningEffort,
    ReasoningEffortController,
    RouteReasoningCapabilities,
    UpdateSupport,
    parse_effort,
)
from .provider_discovery.adapter_types import catalog_entry_from_snapshot_entry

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
_COMPANION_FORMAT_MAP: Mapping[str, str] = {"text": "text", "chart": "chart", "paired": "chart"}
_COMPANION_ORDER_MAP: Mapping[str, str] = {
    "summary_first": "source", "comparison_first": "regressions_first", "evidence_first": "regressions_first",
}
_COMPANION_LENGTH_MAP: Mapping[str, str] = {"concise": "brief", "standard": "brief", "detailed": "full"}
_COMPANION_PLACEMENT_MAP: Mapping[str, str] = {"floating": "floating", "tiled": "tui", "inline": "text"}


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
    companion_preferences: Mapping[str, str]
    recall_opt_in: bool
    recall_selection: RecallSelection | None
    rendered_block: str


def _companion_view(resolved: Mapping[str, EffectivePreference]) -> dict[str, str]:
    return {
        "density": resolved["density"].value,
        "format": _COMPANION_FORMAT_MAP.get(resolved["display_mode"].value, resolved["display_mode"].value),
        "length": _COMPANION_LENGTH_MAP.get(resolved["length"].value, resolved["length"].value),
        "order": _COMPANION_ORDER_MAP.get(resolved["ordering"].value, resolved["ordering"].value),
        "placement": _COMPANION_PLACEMENT_MAP.get(resolved["placement"].value, resolved["placement"].value),
        "reporting_units": resolved["reporting_units"].value,
        "timing": resolved["timing"].value,
    }


def _render_project_context_block(
    *,
    project_id: str,
    preferences: Mapping[str, EffectivePreference],
    companion_preferences: Mapping[str, str],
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
        else PreferenceStore(config.preference_store_path or (home / "interaction-preferences.json"))
    )
    resolved_prefs = pref_store.resolve_all(pid)
    companion_prefs = _companion_view(resolved_prefs)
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
        project_id=pid, preferences=resolved_prefs, companion_preferences=companion_prefs,
        recall_opt_in=recall_opt_in, recall_selection=recall_selection,
        max_bytes=config.recall_max_bytes, max_tokens=config.recall_max_tokens,
    )
    return ResolvedProjectContext(
        project_id=pid, preferences=resolved_prefs, companion_preferences=companion_prefs,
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
    return TransportKind.SHOAL_STEP_V3 if provider_id == "inkling-2-mini" else TransportKind.OPENAI_RESPONSES


def _supported_reasoning_efforts(resolved: ResolvedModelCapabilities | None) -> frozenset[ReasoningEffort]:
    if resolved is not None and resolved.allowed_efforts:
        return frozenset(parse_effort(e.value) for e in resolved.allowed_efforts)
    return frozenset({ReasoningEffort.LOW, ReasoningEffort.MEDIUM, ReasoningEffort.HIGH, ReasoningEffort.XHIGH})


@dataclass(frozen=True, slots=True)
class StepPreparationResult:
    """Prepared step request alongside active runtime decisions for observability and tests."""

    request: dict[str, Any]
    resolved_capabilities: ResolvedModelCapabilities | None = None
    effort_decision: EffortChangeDecision | None = None
    replayed_reasoning_items: tuple[dict[str, Any], ...] = ()
    encrypted_reasoning_params: Mapping[str, Any] = field(default_factory=dict)
    code_mode_enabled: bool = False
    async_tools_enabled: bool = False
    project_context: ResolvedProjectContext | None = None


class ProviderStepRuntimeHooks:
    """Stateful per-session runtime hooks invoked around `provider.infer_shoal_step`."""

    def __init__(
        self,
        *,
        reasoning_controller: ReasoningEffortController | None = None,
        interleaved_store: InterleavedReasoningStore | None = None,
        catalog_snapshot: CatalogSnapshot | None = None,
        adapter_support: AdapterSupport | None = None,
        role_permissions: RoleModelPermissions | None = None,
        observed_wire_support: ObservedWireSupport | None = None,
        account_id: str | None = None,
        execution_mode: ExecutionMode = ExecutionMode.STANDARD,
        project_context: ProjectContextConfig | None = None,
    ) -> None:
        self._reasoning_controller = reasoning_controller
        self._interleaved_store = interleaved_store
        self._catalog_snapshot = catalog_snapshot
        self._adapter_support = adapter_support
        self._role_permissions = role_permissions
        self._observed_wire_support = observed_wire_support
        self._account_id = account_id
        self._execution_mode = execution_mode
        self._project_context = project_context
        self._resolved_capabilities: ResolvedModelCapabilities | None = None
        self._last_preparation: StepPreparationResult | None = None
        self._active_turn_id: str = "turn"
        self._pending_request_id: str | None = None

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
            catalog_snapshot=resolved_snapshot,
            account_id=account_id,
            execution_mode=mode,
            project_context=project_ctx,
        )

    @property
    def reasoning_controller(self) -> ReasoningEffortController | None:
        return self._reasoning_controller

    @property
    def interleaved_store(self) -> InterleavedReasoningStore | None:
        return self._interleaved_store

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

    def _ensure_reasoning_controller(
        self,
        request: Mapping[str, Any],
        resolved: ResolvedModelCapabilities | None,
    ) -> ReasoningEffortController | None:
        if self._reasoning_controller is not None:
            return self._reasoning_controller
        requested_effort = request.get("effort")
        if not isinstance(requested_effort, str) or not requested_effort.strip():
            return None
        provider_id = str(request.get("provider") or "inkling-2-mini")
        model_id = str(request.get("model") or provider_id)
        role = str(request.get("role") or "core")
        supported = _supported_reasoning_efforts(resolved)
        parsed = parse_effort(requested_effort)
        if parsed not in supported:
            supported = frozenset((*supported, parsed))
        cache_safe = (
            resolved is not None
            and resolved.affordances.cache_preserving_effort_change is SupportState.SUPPORTED
        )
        caps = RouteReasoningCapabilities(
            binding=ReasoningBinding(
                account_id=self._account_id or "local", role=role, model_id=model_id,
                mode=self._execution_mode.value, transport="responses",
            ),
            supported_efforts=supported, default_effort=parsed,
            update_support=UpdateSupport.VERIFIED_CACHE_SAFE if cache_safe else UpdateSupport.UNKNOWN,
            single_agent_responses=cache_safe,
        )
        self._reasoning_controller = ReasoningEffortController(
            caps,
            initial_effort=parsed,
            has_history=bool(request.get("history") or request.get("step", 0)),
        )
        return self._reasoning_controller

    def _ensure_interleaved_store(
        self, request: Mapping[str, Any]
    ) -> tuple[InterleavedReasoningStore, ReasoningScope]:
        if self._interleaved_store is not None:
            return self._interleaved_store, self._interleaved_store.scope
        provider_id = str(request.get("provider") or "inkling-2-mini")
        model_id = str(request.get("model") or provider_id)
        scope = ReasoningScope(
            run_id=str(request.get("run") or request.get("identity") or "run"),
            conversation_id=str(request.get("turn") or request.get("identity") or "conversation"),
            model_identity=f"{provider_id}:{model_id}",
        )
        self._interleaved_store = InterleavedReasoningStore(scope)
        return self._interleaved_store, scope

    def prepare_request(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Apply capability resolution, cache-safe effort control, and interleaved replay."""
        prepared = dict(request)
        self._active_turn_id = str(request.get("turn") or request.get("identity") or "turn")
        resolved = self._resolve_capabilities(prepared)
        if resolved is not None and resolved.identity is not None and "model" not in prepared:
            prepared["model"] = resolved.identity.model_id

        effort_decision: EffortChangeDecision | None = None
        controller = self._ensure_reasoning_controller(prepared, resolved)
        requested_effort = prepared.get("effort")
        if controller is not None and isinstance(requested_effort, str) and requested_effort.strip():
            target = parse_effort(requested_effort)
            if target != controller.effective_effort or controller.pending_intent is not None:
                effort_decision = controller.request_effort_change(target)
            if (
                effort_decision is not None
                and effort_decision.disposition is EffortChangeDisposition.DEFERRED_UNTIL_COMPACTION
            ):
                prepared["effort"] = controller.effective_effort.value
            elif (
                effort_decision is not None
                and effort_decision.disposition is EffortChangeDisposition.STAGED_CONFIGURATION_UPDATE
                and effort_decision.staged_update is not None
            ):
                req_id = f"step-{prepared.get('step', 0)}-{self._active_turn_id}"
                plan = controller.build_next_request_plan(
                    {"role": "user", "content": str(prepared.get("context", ""))},
                    request_id=req_id,
                )
                self._pending_request_id = req_id
                prepared["effort"] = plan.top_level_effort.value
                prepared["configuration_updates"] = [
                    dict(item) for item in plan.items if item.get("type") == "configuration_update"
                ]
            else:
                prepared["effort"] = controller.effective_effort.value

        replayed: tuple[dict[str, Any], ...] = ()
        if self._interleaved_store is not None and len(self._interleaved_store) > 0:
            replayed = self._interleaved_store.replay_items(
                self._interleaved_store.scope,
                turn_id=self._active_turn_id,
                include_cross_turn=True,
            )
            if replayed:
                existing = list(prepared.get("interleaved_reasoning_items", ()))
                prepared["interleaved_reasoning_items"] = [*existing, *replayed]

        encrypted_params: dict[str, Any] = {}
        if resolved is not None:
            supports_encrypted = (
                resolved.affordances.interleaved_reasoning
                is InterleavedReasoningSupport.RESPONSES_REPLAY
                and resolved.affordances.interleaved_reasoning_verified
            )
            encrypted_params = build_encrypted_reasoning_params(
                stateless_responses=True,
                route_supports_encrypted=supports_encrypted,
            )
            if encrypted_params.get("include"):
                prepared["encrypted_reasoning_params"] = dict(encrypted_params)

        code_mode_enabled = (
            resolved is not None
            and resolved.affordances.code_mode in {CodeModeSupport.PORTABLE, CodeModeSupport.NATIVE}
        )
        async_tools_enabled = (
            resolved is not None and resolved.affordances.async_tools is SupportState.SUPPORTED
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

        self._last_preparation = StepPreparationResult(
            request=prepared,
            resolved_capabilities=resolved,
            effort_decision=effort_decision,
            replayed_reasoning_items=replayed,
            encrypted_reasoning_params=encrypted_params,
            code_mode_enabled=code_mode_enabled,
            async_tools_enabled=async_tools_enabled,
            project_context=resolved_project_ctx,
        )
        return prepared

    def observe_event(self, event: Mapping[str, Any]) -> None:
        """Capture streamed opaque/encrypted reasoning items without logging their contents."""
        if event.get("type") != "response.output_item.done":
            return
        item = event.get("item")
        if not isinstance(item, Mapping) or item.get("type") != "reasoning":
            return
        encrypted, item_id = item.get("encrypted_content"), item.get("id")
        if not (isinstance(encrypted, str) and encrypted.strip() and isinstance(item_id, str) and item_id.strip()):
            return
        store, scope = self._ensure_interleaved_store({})
        summary = item.get("summary")
        texts = (
            [str(b.get("text")) for b in summary if isinstance(b, Mapping) and isinstance(b.get("text"), str)]
            if isinstance(summary, list)
            else []
        )
        store.append_opaque_reasoning(
            scope,
            item_id=item_id,
            turn_id=self._active_turn_id,
            encrypted_content=encrypted,
            context_kind=ReasoningContextKind.CURRENT_TURN_REPLAY,
            summary_text="\n".join(texts) if texts else None,
        )

    def finalize_response(self, result: Mapping[str, Any], function_calls: Sequence[Any]) -> None:
        """Persist response reasoning items and function calls for next-step interleaved replay."""
        if self._pending_request_id is not None and self._reasoning_controller is not None:
            self._reasoning_controller.record_response_accepted(self._pending_request_id)
            self._pending_request_id = None
        reasoning_items = result.get("reasoning_items")
        if isinstance(reasoning_items, Sequence) and not isinstance(reasoning_items, (str, bytes)):
            for entry in reasoning_items:
                if isinstance(entry, Mapping):
                    self.observe_event({"type": "response.output_item.done", "item": entry})
        if function_calls and self._interleaved_store is not None:
            store = self._interleaved_store
            for call in function_calls:
                call_id, name = getattr(call, "call_id", None), getattr(call, "name", None)
                item_id = getattr(call, "item", None) or call_id
                raw_args = getattr(call, "arguments", "{}")
                if not isinstance(call_id, str) or not isinstance(name, str):
                    continue
                try:
                    parsed = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except (TypeError, ValueError):
                    parsed = {"raw": str(raw_args)}
                store.append_tool_call(
                    store.scope,
                    item_id=str(item_id),
                    turn_id=self._active_turn_id,
                    call_id=call_id,
                    tool_name=name,
                    arguments=parsed if isinstance(parsed, Mapping) else {"value": parsed},
                )

    def record_step_failed(self) -> None:
        """Abort any in-flight configuration_update plan when a step faults."""
        if self._pending_request_id is not None and self._reasoning_controller is not None:
            self._reasoning_controller.record_response_failed(self._pending_request_id)
            self._pending_request_id = None

    def record_tool_output(self, *, item_id: str, call_id: str, output: Any) -> None:
        """Record a settled tool output in exact sequence order after its function call."""
        if self._interleaved_store is None:
            return
        self._interleaved_store.append_tool_output(
            self._interleaved_store.scope,
            item_id=item_id,
            turn_id=self._active_turn_id,
            call_id=call_id,
            output=output,
        )

    def build_code_mode_executor(
        self,
        *,
        budgets: CodeModeBudgets | None = None,
        grant_checker: Callable[[str, str, Mapping[str, Any]], GrantDecision] | None = None,
        approval_hook: Callable[[str, str, Mapping[str, Any], ToolRiskClass], ApprovalDecision] | None = None,
    ) -> PortableCodeModeExecutor | None:
        """Construct a bounded `PortableCodeModeExecutor` when enabled by resolved capabilities."""
        resolved = self._resolved_capabilities
        if resolved is None or resolved.affordances.code_mode not in {
            CodeModeSupport.PORTABLE,
            CodeModeSupport.NATIVE,
        }:
            return None
        return PortableCodeModeExecutor(
            budgets=budgets,
            grant_checker=grant_checker,
            approval_hook=approval_hook,
        )

    def build_async_tool_coordinator(
        self,
        *,
        store: AsyncToolStateStore | None = None,
        tools: Sequence[AsyncToolSpec] = (),
        provider_mode: ProviderExecutionMode = ProviderExecutionMode.SINGLE_AGENT,
    ) -> AsyncToolCoordinator | None:
        """Construct an `AsyncToolCoordinator` when enabled by resolved model capabilities."""
        resolved = self._resolved_capabilities
        if resolved is None or resolved.affordances.async_tools is not SupportState.SUPPORTED:
            return None
        model_id = resolved.identity.model_id if resolved.identity is not None else "unknown"
        route_caps = AsyncToolRouteCapabilities(
            model_id=model_id,
            transport=resolved.binding.transport.value,
            async_tools_verified=True,
            provider_mode=provider_mode,
        )
        coordinator = AsyncToolCoordinator(route_caps, store=store)
        for spec in tools:
            coordinator.register_tool(spec)
        return coordinator
