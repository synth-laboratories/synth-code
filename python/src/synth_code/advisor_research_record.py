"""Feature-gated Python runtime hook wiring the research record into Advisor (SYN-6638).

The native Advisor turn loop, instruction assembly, and tool dispatch reside in Rust:
- Turn context recording/rendering: ``src/turn_context/docs.rs`` (``record`` and ``instructions``)
- Native tool registry: ``src/agent_tools.rs`` (``LANE_TOOLS`` and ``side_tools``)
- Memory tool/index helpers: ``src/agent_tools/memory.rs`` and ``src/turn_context/memory_index.rs``

This module exposes the single pure-Python boundary reusing ``research_record_tools`` and
``format_advisor_brief`` enabled by default via ``ADVISOR_RESEARCH_RECORD_ENABLED`` whenever the
compiled edition ships ``Feature.MEMORY`` (no opt-in toggle or env flag). When unavailable, it
performs zero filesystem I/O, exposes zero tool schemas, returns a typed refusal (code, stage,
cause), and leaves the plain baseline context byte-for-byte unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .edition import Feature, feature_available
from .memory.redact import redact
from .research_record import (
    DEFAULT_BRIEF_BYTES,
    DEFAULT_QUERY_BYTES,
    DEFAULT_QUERY_RESULTS,
    BuildProvenance,
    RecordErrorCode,
    ResearchRecordError,
    ResearchRecordStore,
    default_record_dir,
    format_advisor_brief,
    req_slug,
)
from .research_record_tools import (
    RECORD_TOOL_SCHEMAS,
    ToolContext,
    dispatch_record_tool,
)

__all__ = [
    "ADVISOR_RESEARCH_RECORD_ENABLED",
    "MEMORY_DISABLED_CAUSE",
    "MEMORY_DISABLED_ERROR_CODE",
    "MEMORY_DISABLED_STAGE",
    "AdvisorRecordConfig",
    "advisor_record_tool_schemas",
    "build_advisor_record_brief",
    "dispatch_advisor_record_tool",
    "inject_advisor_record_brief",
    "is_memory_enabled",
]

# Default-on code switch (no opt-in flag or env var); still requires Feature.MEMORY.
ADVISOR_RESEARCH_RECORD_ENABLED: bool = True
MEMORY_DISABLED_ERROR_CODE = "memory_feature_disabled"
MEMORY_DISABLED_STAGE = "admission"
MEMORY_DISABLED_CAUSE = "memory_feature_unavailable"
_EMPTY_SCHEMAS: Mapping[str, Mapping[str, Any]] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class AdvisorRecordConfig:
    """Explicit query and tool-execution scope for one Advisor session."""

    project_id: str
    session_id: str
    store_dir: Path | None = None
    repo_root: Path | None = None
    artifact_root: Path | None = None
    author_role: str = "advisor"
    exclude_session_id: str | None = None
    tags: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    run_ids: tuple[str, ...] = ()
    text_query: str = ""
    limit: int = DEFAULT_QUERY_RESULTS
    max_bytes: int = DEFAULT_QUERY_BYTES
    brief_max_bytes: int = DEFAULT_BRIEF_BYTES
    build: BuildProvenance = field(default_factory=BuildProvenance)

    def __post_init__(self) -> None:
        req_slug(self.project_id, "config.project_id")
        req_slug(self.session_id, "config.session_id")
        req_slug(self.author_role, "config.author_role")
        if self.exclude_session_id is not None:
            req_slug(self.exclude_session_id, "config.exclude_session_id")
        if (self.store_dir is None) == (self.repo_root is None):
            raise ResearchRecordError(
                RecordErrorCode.SCHEMA_INVALID,
                "provide_exactly_one_of:store_dir,repo_root",
            )

    def resolved_store_dir(self) -> Path:
        if self.store_dir is not None:
            return self.store_dir
        assert self.repo_root is not None
        return default_record_dir(self.repo_root)


def is_memory_enabled(
    *,
    feature_checker: Callable[[Feature], bool] = feature_available,
) -> bool:
    """Return True when the hook constant is enabled and the edition ships `Feature.MEMORY`."""
    return ADVISOR_RESEARCH_RECORD_ENABLED and bool(feature_checker(Feature.MEMORY))


def advisor_record_tool_schemas(
    *,
    feature_checker: Callable[[Feature], bool] = feature_available,
) -> Mapping[str, Mapping[str, Any]]:
    """Return research-record tool schemas when `memory` is available, or an empty mapping otherwise."""
    if not is_memory_enabled(feature_checker=feature_checker):
        return _EMPTY_SCHEMAS
    return RECORD_TOOL_SCHEMAS


def dispatch_advisor_record_tool(
    config: AdvisorRecordConfig,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    feature_checker: Callable[[Feature], bool] = feature_available,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Dispatch one Advisor research-record tool call, failing closed when `memory` is unavailable."""
    if not is_memory_enabled(feature_checker=feature_checker):
        safe_tool, _ = redact(str(tool_name))
        return {
            "ok": False,
            "tool": safe_tool,
            "error": {
                "code": MEMORY_DISABLED_ERROR_CODE,
                "stage": MEMORY_DISABLED_STAGE,
                "cause": MEMORY_DISABLED_CAUSE,
                "detail": "research record tools require the memory feature",
            },
        }
    store = ResearchRecordStore(config.resolved_store_dir())
    ctx = ToolContext(
        project_id=config.project_id,
        session_id=config.session_id,
        author_role=config.author_role,
        build=config.build,
        now=now,
        artifact_root=config.artifact_root if config.artifact_root is not None else config.repo_root,
    )
    return dispatch_record_tool(store, tool_name, arguments, ctx)


def build_advisor_record_brief(
    config: AdvisorRecordConfig,
    *,
    feature_checker: Callable[[Feature], bool] = feature_available,
) -> str | None:
    """Query the record and render `format_advisor_brief`, returning None when `memory` is unavailable."""
    if not is_memory_enabled(feature_checker=feature_checker):
        return None
    store = ResearchRecordStore(config.resolved_store_dir())
    result = store.query_record(
        project_id=config.project_id,
        exclude_session_id=config.exclude_session_id,
        tags=config.tags,
        entities=config.entities,
        run_ids=config.run_ids,
        text_query=config.text_query,
        limit=config.limit,
        max_bytes=config.max_bytes,
    )
    return format_advisor_brief(
        result.matches,
        max_bytes=config.brief_max_bytes,
        withdrawn_count=result.withdrawn_count,
        superseded_count=result.superseded_count,
        record_revision=result.record_revision,
        log_sha256=result.log_sha256,
    )


def inject_advisor_record_brief(
    base_context: str,
    config: AdvisorRecordConfig,
    *,
    feature_checker: Callable[[Feature], bool] = feature_available,
) -> str:
    """Append the formatted research-record brief when `memory` is available; untouched otherwise."""
    brief = build_advisor_record_brief(config, feature_checker=feature_checker)
    if brief is None:
        return base_context
    if not base_context:
        return brief
    return f"{base_context.rstrip()}\n\n{brief}"
