"""Contextual integration recommender and explicit owner consent gate (SUB-328).

Powers *"what would help here?"* so agents use the exact same capability catalogue and
readiness snapshot the user sees, recommend a fitting optional integration in one crisp
task-specific sentence, prefer silence when no integration genuinely advances the current
research decision, and fail closed without explicit owner consent.

This module provides:

1. **Shared Capability Catalogue (`IntegrationCapability`, `DEFAULT_INTEGRATION_CATALOGUE`)**:
   Declares the core optional integrations (``local_index``, ``synth_index``,
   ``hillclimb_gepa``, ``rex_workspace``, ``mcp_events``, ``econ_pack``,
   ``side_agents_mcp``) aligned with ``integration_lifecycle.py`` descriptors and
   ``readiness_snapshot.py`` readiness dimensions.

2. **Contextual Recommendation Engine (`TaskContext`, `IntegrationRecommendation`, `recommend_integrations`)**:
   Evaluates task relevance against the researcher's current question/goal, available
   artifacts, enabled integrations, live readiness snapshot, platform compatibility, and
   dismissed/snoozed preferences. Returns at most ``max_recommendations`` (default ``2``)
   ranked items, each carrying a strictly validated single task-specific sentence, or
   ``[]`` when nothing genuinely helps.

3. **Explicit Owner Consent & Reversible Lifecycle (`ConsentDecision`, `RecommendationConsentStore`, `apply_recommendation`, `disable_integration`)**:
   Never auto-enables: ``apply_recommendation`` raises ``OwnerConsentRequiredError``
   unless passed an explicit approved ``ConsentDecision`` matching the recommended
   integration. Persists owner decisions (``approve``, ``dismiss``, ``snooze``,
   ``disable``) and an audit trail in an atomic, symlink-safe (``O_NOFOLLOW``) ``0o600``
   JSON store, and supports instant reversible disable restoring prior state.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import json
import os
import re
import stat
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from .integration_lifecycle import (
    DEFAULT_INTEGRATION_CATALOG as LIFECYCLE_INTEGRATION_CATALOG,
)
from .integration_lifecycle import (
    ActivationReceipt,
    DisableReceipt,
    IntegrationDescriptor,
    IntegrationLifecycleStore,
)
from .limits import LIMITS
from .readiness_snapshot import (
    ExperimentalCatalog,
    ExperimentState,
    ExternalHostStatus,
    OptimizerLaunchStatus,
    PluginReadiness,
    PluginStatus,
    ReadinessSnapshot,
    RexIntegrationStatus,
    scrub_secret_text,
)

__all__ = [
    "CONSENT_STORE_SCHEMA",
    "CORE_INTEGRATION_IDS",
    "DEFAULT_INTEGRATION_CATALOGUE",
    "ActivationOutcome",
    "AuditEntry",
    "ConsentAction",
    "ConsentDecision",
    "ConsentStorageError",
    "DisableOutcome",
    "IntegrationCapability",
    "IntegrationRecommendation",
    "IntegrationRecommenderError",
    "IntegrationUnavailableError",
    "OwnerConsentRequiredError",
    "ReadinessStatus",
    "RecommendationConsentStore",
    "RecommendationValidationError",
    "TaskContext",
    "apply_recommendation",
    "default_integration_catalogue",
    "disable_integration",
    "evaluate_capability_readiness",
    "normalize_integration_id",
    "recommend_integrations",
    "resolve_lifecycle_descriptor",
    "validate_one_sentence_rationale",
]

CONSENT_STORE_SCHEMA = "synth.integration-recommender-consent.v1"

CORE_INTEGRATION_IDS: tuple[str, ...] = (
    "local_index",
    "synth_index",
    "hillclimb_gepa",
    "rex_workspace",
    "mcp_events",
    "econ_pack",
    "side_agents_mcp",
)

_store_bytes_max = LIMITS.runtime_registry_credential_bytes_max
_ID_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$")
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_MULTI_PUNCT_RE = re.compile(r"(?:\.\.|!!|\?\?|\?!|!\?)")
_SAFE_ABBREV_RE = re.compile(r"\b(?:e\.g\.|i\.e\.|vs\.|etc\.)", re.IGNORECASE)
_DOT_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+")
_SENTENCE_SPLIT_RE = re.compile(r"[.!?]\s+\S")
_STOP_WORDS: frozenset[str] = frozenset({
    "a",
    "about",
    "an",
    "and",
    "any",
    "are",
    "as",
    "at",
    "be",
    "by",
    "can",
    "could",
    "do",
    "does",
    "for",
    "from",
    "get",
    "have",
    "help",
    "here",
    "how",
    "i",
    "if",
    "in",
    "into",
    "is",
    "it",
    "its",
    "let",
    "me",
    "my",
    "need",
    "of",
    "on",
    "or",
    "our",
    "please",
    "should",
    "so",
    "that",
    "the",
    "their",
    "there",
    "these",
    "this",
    "to",
    "us",
    "use",
    "using",
    "want",
    "we",
    "what",
    "when",
    "where",
    "which",
    "why",
    "with",
    "would",
    "you",
    "your",
})


# ---------------------------------------------------------------- enums & errors


class ReadinessStatus(StrEnum):
    """Unified readiness state for a recommended integration."""

    READY = "ready"
    NEEDS_SETUP = "needs_setup"
    NEEDS_AUTH = "needs_auth"
    UNAVAILABLE = "unavailable"


class ConsentAction(StrEnum):
    """Owner decision recorded for an integration recommendation."""

    APPROVE = "approve"
    DISMISS = "dismiss"
    SNOOZE = "snooze"
    DISABLE = "disable"


class IntegrationRecommenderError(ValueError):
    """Base typed error for contextual integration recommendation and consent operations."""

    code = "integration_recommender_error"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        self.detail = detail
        super().__init__(f"{self.code}: {detail}")


class RecommendationValidationError(IntegrationRecommenderError):
    """Raised when a capability, context, rationale, or decision violates invariants."""

    code = "recommendation_validation_error"


class OwnerConsentRequiredError(IntegrationRecommenderError):
    """Raised when enabling an integration lacks valid, explicit owner consent."""

    code = "owner_consent_required"


class IntegrationUnavailableError(IntegrationRecommenderError):
    """Raised when attempting to enable an integration that is unavailable on this host."""

    code = "integration_unavailable"


class ConsentStorageError(IntegrationRecommenderError):
    """Raised when durable consent storage is corrupt, symlinked, or unreadable."""

    code = "consent_storage_error"


# ---------------------------------------------------------------- time & file helpers


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc_timestamp(value: datetime | str, field_name: str) -> datetime:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    if not isinstance(value, str) or not value.strip():
        raise RecommendationValidationError(f"{field_name} must be an ISO-8601 timestamp or datetime")
    raw = value.strip()
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise RecommendationValidationError(f"{field_name} is not a valid ISO-8601 timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _format_utc_timestamp(value: datetime | str, field_name: str) -> str:
    return _parse_utc_timestamp(value, field_name).isoformat(timespec="seconds").replace("+00:00", "Z")


def _require_non_empty(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RecommendationValidationError(f"{field_name} must be a non-empty string")
    return scrub_secret_text(value).strip()


def _require_identifier(value: object, field_name: str) -> str:
    text = _require_non_empty(value, field_name)
    if not _ID_SLUG_RE.match(text):
        raise RecommendationValidationError(f"{field_name} contains invalid characters: {text!r}")
    return text


def _normalize_str_tuple(
    values: Iterable[str],
    field_name: str,
    *,
    deduplicate: bool = True,
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise RecommendationValidationError(f"{field_name} must be an iterable of strings, not a bare string")
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        clean = _require_non_empty(item, f"{field_name} entry")
        if deduplicate:
            if clean in seen:
                continue
            seen.add(clean)
        out.append(clean)
    return tuple(out)


def _reject_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ConsentStorageError(f"{label} must not be a symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ConsentStorageError(f"{label} must be a regular file: {path}")


def _read_regular_file_bytes(path: Path, label: str, *, max_bytes: int | None = None) -> bytes | None:
    """Read a regular file safely without following symlinks; returns None if absent."""
    _reject_symlink(path, label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ConsentStorageError(f"{label} must not be a symlink: {path}") from exc
        raise ConsentStorageError(f"failed to open {label} {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConsentStorageError(f"{label} must be a regular file: {path}")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ConsentStorageError(f"{label} exceeds maximum permitted size ({st.st_size} bytes)")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _atomic_write_bytes(
    path: Path,
    payload: bytes,
    *,
    mode: int = 0o600,
    label: str = "consent store",
) -> None:
    """Atomically write bytes with fsync, exclusive temp file, and no symlink following."""
    _reject_symlink(path, label)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path = parent / f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(tmp_path, flags, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        os.chmod(path, mode)
        dir_fd = -1
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            if dir_fd >= 0:
                os.close(dir_fd)
    except Exception:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


# ---------------------------------------------------------------- rationale validation


def validate_one_sentence_rationale(text: str) -> str:
    """Validate that ``text`` is strictly one clear, secret-free, single-line sentence."""
    if not isinstance(text, str) or not text.strip():
        raise RecommendationValidationError("one_sentence_rationale must be a non-empty string")
    if "\n" in text or "\r" in text:
        raise RecommendationValidationError("one_sentence_rationale must be a single line without newlines")
    cleaned = scrub_secret_text(text).strip()
    if len(cleaned) > 300:
        raise RecommendationValidationError("one_sentence_rationale must be at most 300 characters")
    if cleaned[-1] not in ".!?":
        raise RecommendationValidationError(
            "one_sentence_rationale must end with terminal sentence punctuation ('.', '?', or '!')"
        )
    if _MULTI_PUNCT_RE.search(cleaned):
        raise RecommendationValidationError(
            "one_sentence_rationale must not contain repeated terminal punctuation"
        )
    words = cleaned.split()
    if len(words) < 5:
        raise RecommendationValidationError(
            "one_sentence_rationale must be a complete sentence of at least 5 words"
        )
    # Mask safe dot-bearing tokens (filenames, versions, abbreviations) before checking sentence splits.
    body = cleaned[:-1]
    masked = _SAFE_ABBREV_RE.sub("abbrev", body)
    masked = _DOT_TOKEN_RE.sub("token", masked)
    if _SENTENCE_SPLIT_RE.search(masked) is not None or "?" in masked or "!" in masked:
        raise RecommendationValidationError(
            "one_sentence_rationale must contain strictly one sentence"
        )
    if "." in masked:
        raise RecommendationValidationError(
            "one_sentence_rationale must contain strictly one sentence"
        )
    return cleaned


# ---------------------------------------------------------------- shared capability catalogue


@dataclass(frozen=True, slots=True)
class IntegrationCapability:
    """Shared capability catalogue entry aligned with lifecycle descriptors and readiness checks."""

    integration_id: str
    display_name: str
    summary: str
    what_researcher_gets_back: str
    reversible_disable_command: str
    default_prerequisites: tuple[str, ...]
    strong_phrases: tuple[str, ...]
    keywords: tuple[str, ...]
    artifact_hints: tuple[str, ...]
    supported_platforms: tuple[str, ...] = ("darwin", "linux", "win32")
    lifecycle_id: str | None = None
    aliases: tuple[str, ...] = ()
    channel: str = "optional"
    requires_auth: bool = False
    readiness_dimension: str | None = None
    rationale_clause: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "integration_id", _require_identifier(self.integration_id, "integration_id"))
        object.__setattr__(self, "display_name", _require_non_empty(self.display_name, "display_name"))
        object.__setattr__(self, "summary", _require_non_empty(self.summary, "summary"))
        object.__setattr__(
            self,
            "what_researcher_gets_back",
            _require_non_empty(self.what_researcher_gets_back, "what_researcher_gets_back"),
        )
        object.__setattr__(
            self,
            "reversible_disable_command",
            _require_non_empty(self.reversible_disable_command, "reversible_disable_command"),
        )
        object.__setattr__(
            self,
            "default_prerequisites",
            _normalize_str_tuple(self.default_prerequisites, "default_prerequisites"),
        )
        object.__setattr__(
            self,
            "strong_phrases",
            tuple(p.lower() for p in _normalize_str_tuple(self.strong_phrases, "strong_phrases")),
        )
        object.__setattr__(
            self,
            "keywords",
            tuple(k.lower() for k in _normalize_str_tuple(self.keywords, "keywords")),
        )
        object.__setattr__(
            self,
            "artifact_hints",
            tuple(a.lower() for a in _normalize_str_tuple(self.artifact_hints, "artifact_hints")),
        )
        object.__setattr__(
            self,
            "supported_platforms",
            tuple(p.lower() for p in _normalize_str_tuple(self.supported_platforms, "supported_platforms")),
        )
        if self.lifecycle_id is not None:
            object.__setattr__(self, "lifecycle_id", _require_identifier(self.lifecycle_id, "lifecycle_id"))
        object.__setattr__(
            self,
            "aliases",
            tuple(a.lower() for a in _normalize_str_tuple(self.aliases, "aliases")),
        )
        object.__setattr__(self, "channel", _require_non_empty(self.channel, "channel"))
        if not isinstance(self.requires_auth, bool):
            raise RecommendationValidationError("requires_auth must be a bool")
        if self.readiness_dimension is not None:
            object.__setattr__(
                self,
                "readiness_dimension",
                _require_non_empty(self.readiness_dimension, "readiness_dimension"),
            )
        clause = (
            _require_non_empty(self.rationale_clause, "rationale_clause")
            if self.rationale_clause
            else self.summary.rstrip(".")
        )
        object.__setattr__(self, "rationale_clause", clause)

    def all_known_ids(self) -> frozenset[str]:
        ids = {self.integration_id.lower(), *(a.lower() for a in self.aliases)}
        if self.lifecycle_id is not None:
            ids.add(self.lifecycle_id.lower())
        return frozenset(ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "integration_id": self.integration_id,
            "display_name": self.display_name,
            "summary": self.summary,
            "what_researcher_gets_back": self.what_researcher_gets_back,
            "reversible_disable_command": self.reversible_disable_command,
            "default_prerequisites": list(self.default_prerequisites),
            "supported_platforms": list(self.supported_platforms),
            "lifecycle_id": self.lifecycle_id,
            "aliases": list(self.aliases),
            "channel": self.channel,
            "requires_auth": self.requires_auth,
            "readiness_dimension": self.readiness_dimension,
        }


def default_integration_catalogue() -> dict[str, IntegrationCapability]:
    """Return a fresh copy of the shared core optional integration catalogue."""
    entries = (
        IntegrationCapability(
            integration_id="local_index",
            display_name="Local Index",
            summary="Read-only local workspace ledger and historical run query index.",
            what_researcher_gets_back=(
                "Read-only search results over prior workspace runs, artifacts, and ledger rows with citations."
            ),
            reversible_disable_command="synth-code integrations disable local_index",
            default_prerequisites=(
                "Owner opt-in via `/experimental` for `local-index`.",
                "Readable local workspace SQLite ledger or snapshot.",
            ),
            strong_phrases=(
                "prior run",
                "prior runs",
                "past run",
                "past runs",
                "workspace history",
                "search history",
                "previous experiment",
                "previous experiments",
                "local index",
                "workspace ledger",
                "sqlite ledger",
                "compare past",
                "find earlier",
                "artifact history",
                "earlier run",
                "earlier runs",
            ),
            keywords=(
                "ledger",
                "history",
                "historical",
                "index",
                "earlier",
                "prior",
                "sqlite",
                "journal",
                "traces",
                "previous",
            ),
            artifact_hints=(
                ".sqlite",
                ".db",
                "ledger",
                "history",
                "journal",
                "local_index",
                "snapshot",
            ),
            supported_platforms=("darwin", "linux", "win32"),
            lifecycle_id="local-index",
            aliases=("local-index", "workspace_ledger"),
            channel="experimental",
            requires_auth=False,
            readiness_dimension="plugin:local-index",
            rationale_clause="lets you search prior local workspace runs and ledger rows read-only",
        ),
        IntegrationCapability(
            integration_id="synth_index",
            display_name="Synth Index",
            summary="Authenticated cross-workspace semantic search across shared team runs and knowledge.",
            what_researcher_gets_back=(
                "Ranked cross-workspace matches linking related team runs, findings, and reference artifacts."
            ),
            reversible_disable_command="synth-code integrations disable synth_index",
            default_prerequisites=(
                "Active Synth account sign-in (`synth-code login`).",
                "Workspace access to the shared Synth Index corpus.",
            ),
            strong_phrases=(
                "across workspaces",
                "cross-workspace",
                "cross workspace",
                "team runs",
                "shared index",
                "synth index",
                "organization history",
                "org-wide",
                "remote index",
                "hosted index",
                "across repos",
                "across projects",
                "other teams",
            ),
            keywords=(
                "cross-project",
                "team-wide",
                "corpus",
                "shared",
                "organization",
                "remote",
                "teammates",
                "colleagues",
            ),
            artifact_hints=(
                "remote_index",
                "shared_runs",
                "org_manifest",
                "corpus",
                "synth_index",
            ),
            supported_platforms=("darwin", "linux", "win32"),
            lifecycle_id=None,
            aliases=("synth-index", "hosted_index"),
            channel="optional",
            requires_auth=True,
            readiness_dimension="account_route",
            rationale_clause="lets you retrieve related team runs and findings across workspaces",
        ),
        IntegrationCapability(
            integration_id="hillclimb_gepa",
            display_name="Hillclimb GEPA",
            summary="Bounded local prompt and program optimization backed by Docker and your customer API key.",
            what_researcher_gets_back=(
                "Candidate prompt or program variants scored on your evaluation benchmark with Pareto deltas."
            ),
            reversible_disable_command="synth-code integrations disable hillclimb_gepa",
            default_prerequisites=(
                "Customer provider API key configured in `/keys`.",
                "Running local Docker daemon and explicit launch consent.",
            ),
            strong_phrases=(
                "optimize prompt",
                "prompt optimization",
                "hillclimb",
                "gepa",
                "improve eval score",
                "evolutionary search",
                "pareto frontier",
                "auto-tune prompt",
                "seed prompt",
                "system prompt",
                "optimize rubric",
                "eval benchmark",
                "recover regression",
                "prompt regression",
            ),
            keywords=(
                "optimize",
                "optimizer",
                "optimization",
                "prompt",
                "prompts",
                "benchmark",
                "eval",
                "evals",
                "rubric",
                "pareto",
                "regression",
                "score",
            ),
            artifact_hints=(
                "eval_spec",
                "eval",
                "benchmark",
                "prompt",
                "rubric",
                "scores.json",
                "dataset",
            ),
            supported_platforms=("darwin", "linux"),
            lifecycle_id="hillclimb-gepa",
            aliases=("hillclimb-gepa", "hillclimb"),
            channel="experimental",
            requires_auth=True,
            readiness_dimension="optimizer_launch",
            rationale_clause="lets you run bounded prompt and program optimization with scored Pareto candidates",
        ),
        IntegrationCapability(
            integration_id="rex_workspace",
            display_name="Rex Workspace",
            summary="Optional Rex terminal pane layouts, idempotent splits, and floating live views.",
            what_researcher_gets_back=(
                "Live side-by-side terminal splits and floating panels synced to your active research session."
            ),
            reversible_disable_command="synth-code integrations disable rex_workspace",
            default_prerequisites=(
                "Rex terminal installed and verified via `synth-code rex doctor`.",
                "Rex floating-layer and idempotent-split capabilities available.",
            ),
            strong_phrases=(
                "split pane",
                "split panes",
                "side-by-side",
                "side by side",
                "floating panel",
                "floating layer",
                "rex workspace",
                "terminal layout",
                "live dashboard",
                "watch pane",
                "multi-pane",
                "pane layout",
                "tile panes",
            ),
            keywords=(
                "rex",
                "pane",
                "panes",
                "split",
                "floating",
                "layout",
                "dashboard",
                "tiling",
                "workspace-ui",
            ),
            artifact_hints=(
                "rex_recipe",
                "layout.lua",
                "panel_spec",
                "glyph_view",
                "views.toml",
            ),
            supported_platforms=("darwin", "linux"),
            lifecycle_id=None,
            aliases=("rex-workspace", "rex", "rex_integration"),
            channel="optional",
            requires_auth=False,
            readiness_dimension="rex_integration",
            rationale_clause="lets you arrange side-by-side terminal panes and floating live views",
        ),
        IntegrationCapability(
            integration_id="mcp_events",
            display_name="MCP Events",
            summary="Live MCP server event bridge and workspace event stream subscriptions.",
            what_researcher_gets_back=(
                "Structured real-time event stream notifications from connected MCP servers and workspace tools."
            ),
            reversible_disable_command="synth-code integrations disable mcp_events",
            default_prerequisites=(
                "Configured MCP server entry in your workspace `/mcp` catalog.",
                "Owner consent to subscribe to workspace event streams.",
            ),
            strong_phrases=(
                "mcp event",
                "mcp events",
                "event stream",
                "subscribe to events",
                "live notifications",
                "tool events",
                "event bridge",
                "mcp server",
                "stream updates",
                "watch events",
                "webhook events",
            ),
            keywords=(
                "mcp",
                "events",
                "subscribe",
                "subscription",
                "stream",
                "streaming",
                "bridge",
                "notifications",
                "webhook",
            ),
            artifact_hints=(
                "mcp.toml",
                "events.jsonl",
                "event_log",
                "mcp_config",
                "mcp_events",
            ),
            supported_platforms=("darwin", "linux", "win32"),
            lifecycle_id=None,
            aliases=("mcp-events", "terminal_events"),
            channel="optional",
            requires_auth=False,
            readiness_dimension="plugin:mcp_events",
            rationale_clause="lets you subscribe to structured real-time MCP server and tool event streams",
        ),
        IntegrationCapability(
            integration_id="econ_pack",
            display_name="Economics Pack",
            summary="Econometric estimators, causal inference diagnostics, and panel-data workflow tools.",
            what_researcher_gets_back=(
                "Reproducible causal estimates, robustness checks, and structured econometric tables from your dataset."
            ),
            reversible_disable_command="synth-code integrations disable econ_pack",
            default_prerequisites=(
                "Bundled `econ` pack available in your workspace environment.",
                "Owner opt-in to enable econometric analysis tools.",
            ),
            strong_phrases=(
                "difference-in-differences",
                "diff-in-diff",
                "panel data",
                "panel dataset",
                "econometric",
                "econometrics",
                "instrumental variable",
                "instrumental variables",
                "causal inference",
                "regression discontinuity",
                "synthetic control",
                "event study",
                "fixed effects",
                "propensity score",
                "econ pack",
                "treatment effect",
                "robust standard errors",
            ),
            keywords=(
                "causal",
                "econometric",
                "counterfactual",
                "stata",
                "heteroskedasticity",
                "panel",
                "gmm",
                "ols",
                "did",
                "rdd",
                "econ",
            ),
            artifact_hints=(
                ".dta",
                "panel_data",
                "panel",
                "econ",
                "treatment",
                "did_",
                "macro_",
            ),
            supported_platforms=("darwin", "linux", "win32"),
            lifecycle_id=None,
            aliases=("econ-pack", "econ"),
            channel="optional",
            requires_auth=False,
            readiness_dimension="plugin:econ_pack",
            rationale_clause="lets you run econometric estimators and causal robustness checks directly on your data",
        ),
        IntegrationCapability(
            integration_id="side_agents_mcp",
            display_name="Side Agents MCP",
            summary="Bounded side-agent delegation, advisor outbox, and external coding host MCP bridge.",
            what_researcher_gets_back=(
                "Independent side-agent reviews, draft verification notes, and scoped external host handoffs."
            ),
            reversible_disable_command="synth-code integrations disable side_agents_mcp",
            default_prerequisites=(
                "Owner opt-in for bounded side-agent delegation or external host registration.",
                "Scoped workspace MCP bridge binding (`codex-host` or local side-agent runtime).",
            ),
            strong_phrases=(
                "side agent",
                "side agents",
                "delegate review",
                "parallel subagent",
                "parallel subagents",
                "background review",
                "second opinion",
                "codex host",
                "external host",
                "advisor review",
                "draft verifier",
                "independent check",
                "side agents mcp",
            ),
            keywords=(
                "subagent",
                "subagents",
                "delegate",
                "delegation",
                "verifier",
                "advisor",
                "codex",
                "outbox",
                "handoff",
            ),
            artifact_hints=(
                "playbook",
                "review_packet",
                "advisor_outbox",
                "codex_config.toml",
                "side_agents",
            ),
            supported_platforms=("darwin", "linux", "win32"),
            lifecycle_id="codex-host",
            aliases=("side-agents-mcp", "codex-host", "codex_host", "subagents"),
            channel="external_host",
            requires_auth=False,
            readiness_dimension="external_host",
            rationale_clause="lets you delegate bounded background verification and scoped external host handoffs",
        ),
    )
    return {entry.integration_id: entry for entry in entries}


DEFAULT_INTEGRATION_CATALOGUE: Mapping[str, IntegrationCapability] = MappingProxyType(
    default_integration_catalogue()
)


def normalize_integration_id(
    raw_id: str,
    catalogue: Mapping[str, IntegrationCapability] | None = None,
) -> str:
    """Resolve an integration ID or alias (hyphenated or underscored) to its canonical ID."""
    clean = _require_identifier(raw_id, "integration_id")
    cat = catalogue if catalogue is not None else DEFAULT_INTEGRATION_CATALOGUE
    if clean in cat:
        return clean
    lowered = clean.lower()
    underscored = lowered.replace("-", "_")
    if underscored in cat:
        return underscored
    for cap in cat.values():
        if lowered in cap.all_known_ids() or underscored in cap.all_known_ids():
            return cap.integration_id
    return clean


def resolve_lifecycle_descriptor(
    integration_id: str,
    catalogue: Mapping[str, IntegrationCapability] | None = None,
) -> IntegrationDescriptor | None:
    """Return the aligned ``IntegrationDescriptor`` from ``integration_lifecycle.py``, if any."""
    cat = catalogue if catalogue is not None else DEFAULT_INTEGRATION_CATALOGUE
    canonical = normalize_integration_id(integration_id, cat)
    cap = cat.get(canonical)
    if cap is not None and cap.lifecycle_id is not None:
        return LIFECYCLE_INTEGRATION_CATALOG.get(cap.lifecycle_id)
    if canonical in LIFECYCLE_INTEGRATION_CATALOG:
        return LIFECYCLE_INTEGRATION_CATALOG[canonical]
    hyphenated = canonical.replace("_", "-")
    return LIFECYCLE_INTEGRATION_CATALOG.get(hyphenated)


# ---------------------------------------------------------------- readiness alignment


def _find_plugin_readiness(
    snapshot: ReadinessSnapshot,
    capability: IntegrationCapability,
) -> PluginReadiness | None:
    targets = capability.all_known_ids()
    for plugin in snapshot.plugins:
        name_lower = plugin.name.lower()
        if name_lower in targets or name_lower.replace("-", "_") in targets:
            return plugin
    return None


def _map_plugin_readiness(
    plugin: PluginReadiness,
    capability: IntegrationCapability,
) -> tuple[ReadinessStatus, tuple[str, ...], bool]:
    prereqs = (plugin.next_action,) if plugin.next_action else capability.default_prerequisites
    if plugin.enabled or plugin.status is PluginStatus.READY:
        return ReadinessStatus.READY, (), plugin.enabled
    if plugin.status is PluginStatus.DISABLED and plugin.available:
        return ReadinessStatus.READY, prereqs, False
    if plugin.status is PluginStatus.MISSING:
        return ReadinessStatus.NEEDS_SETUP, prereqs, False
    return ReadinessStatus.UNAVAILABLE, prereqs, False


def _evaluate_from_mapping_snapshot(
    capability: IntegrationCapability,
    snapshot: Mapping[str, Any],
) -> tuple[ReadinessStatus, tuple[str, ...], bool] | None:
    entry: Any = None
    for candidate_key in (capability.integration_id, capability.lifecycle_id, *capability.aliases):
        if candidate_key is not None and candidate_key in snapshot:
            entry = snapshot[candidate_key]
            break
    if entry is None:
        return None
    if isinstance(entry, ReadinessStatus):
        return entry, (() if entry is ReadinessStatus.READY else capability.default_prerequisites), False
    if isinstance(entry, str):
        try:
            status = ReadinessStatus(entry.strip().lower())
        except ValueError as exc:
            raise RecommendationValidationError(
                f"invalid readiness status {entry!r} for {capability.integration_id!r}"
            ) from exc
        return status, (() if status is ReadinessStatus.READY else capability.default_prerequisites), False
    if isinstance(entry, Mapping):
        raw_status = entry.get("status", entry.get("readiness_status", ReadinessStatus.NEEDS_SETUP.value))
        try:
            status = raw_status if isinstance(raw_status, ReadinessStatus) else ReadinessStatus(str(raw_status).lower())
        except ValueError as exc:
            raise RecommendationValidationError(
                f"invalid readiness status {raw_status!r} for {capability.integration_id!r}"
            ) from exc
        enabled = bool(entry.get("enabled", False))
        raw_prereqs = entry.get("prerequisites")
        if raw_prereqs is None:
            prereqs = () if status is ReadinessStatus.READY else capability.default_prerequisites
        else:
            prereqs = _normalize_str_tuple(raw_prereqs, "prerequisites")
        return status, prereqs, enabled
    raise RecommendationValidationError(
        f"unsupported readiness snapshot entry for {capability.integration_id!r}: {type(entry).__name__}"
    )


def evaluate_capability_readiness(
    capability: IntegrationCapability,
    readiness_snapshot: ReadinessSnapshot | Mapping[str, Any] | None = None,
    *,
    platform: str | None = None,
    experimental_catalog: ExperimentalCatalog | None = None,
) -> tuple[ReadinessStatus, tuple[str, ...], bool]:
    """Derive ``(ReadinessStatus, prerequisites, enabled_in_snapshot)`` using the user's readiness view."""
    if platform is not None and platform.strip():
        norm_platform = platform.strip().lower()
        if norm_platform not in capability.supported_platforms:
            supported = ", ".join(capability.supported_platforms)
            return (
                ReadinessStatus.UNAVAILABLE,
                (f"Unsupported platform {norm_platform!r}; requires one of: {supported}.",),
                False,
            )

    if isinstance(readiness_snapshot, Mapping):
        mapped = _evaluate_from_mapping_snapshot(capability, readiness_snapshot)
        if mapped is not None:
            return mapped

    if experimental_catalog is not None and capability.lifecycle_id in ("hillclimb-gepa", "local-index"):
        exp_entry = experimental_catalog.get_experiment(capability.lifecycle_id)
        if exp_entry.state is ExperimentState.ENABLED:
            prereqs = (exp_entry.next_action,) if exp_entry.next_action else ()
            return ReadinessStatus.READY, prereqs, True
        if exp_entry.state is ExperimentState.INCOMPATIBLE:
            return ReadinessStatus.UNAVAILABLE, (exp_entry.why,), False
        if exp_entry.state is ExperimentState.MISSING:
            prereq = exp_entry.next_action or exp_entry.why
            return ReadinessStatus.NEEDS_SETUP, (prereq,), False
        if exp_entry.state is ExperimentState.DISABLED and readiness_snapshot is None:
            prereq = exp_entry.next_action or exp_entry.why
            return ReadinessStatus.READY, (prereq,), False

    if isinstance(readiness_snapshot, ReadinessSnapshot):
        plugin = _find_plugin_readiness(readiness_snapshot, capability)

        if capability.integration_id == "local_index":
            if plugin is not None:
                return _map_plugin_readiness(plugin, capability)
            return ReadinessStatus.NEEDS_SETUP, capability.default_prerequisites, False

        if capability.integration_id == "synth_index":
            if plugin is not None and plugin.status in (PluginStatus.INCOMPATIBLE, PluginStatus.UNAVAILABLE):
                return _map_plugin_readiness(plugin, capability)
            acct = readiness_snapshot.account_route
            if not acct.credential_present:
                return (
                    ReadinessStatus.NEEDS_AUTH,
                    ("Sign in to a Synth account (`synth-code login`).",),
                    False,
                )
            if acct.stale_or_unavailable:
                reason = acct.reason or "Synth account status is currently unavailable."
                return ReadinessStatus.UNAVAILABLE, (reason,), False
            if plugin is not None:
                return _map_plugin_readiness(plugin, capability)
            return ReadinessStatus.READY, (), False

        if capability.integration_id == "hillclimb_gepa":
            if plugin is not None and plugin.status in (PluginStatus.INCOMPATIBLE, PluginStatus.UNAVAILABLE):
                return _map_plugin_readiness(plugin, capability)
            opt = readiness_snapshot.optimizer_launch
            enabled_flag = bool(plugin.enabled) if plugin is not None else False
            if opt.status is OptimizerLaunchStatus.UNAVAILABLE:
                return (
                    ReadinessStatus.UNAVAILABLE,
                    (opt.reason or "Local optimizer runtime is unavailable.",),
                    enabled_flag,
                )
            if opt.status is OptimizerLaunchStatus.MISSING_CUSTOMER_KEY:
                prereqs = (opt.next_action or "Configure a customer provider API key in `/keys`.",)
                if not opt.docker_available:
                    prereqs = (*prereqs, "Install or start Docker.")
                return ReadinessStatus.NEEDS_AUTH, prereqs, enabled_flag
            if opt.status is OptimizerLaunchStatus.DOCKER_UNAVAILABLE:
                return (
                    ReadinessStatus.NEEDS_SETUP,
                    (opt.next_action or "Install or start Docker, then verify readiness with `/keys`.",),
                    enabled_flag,
                )
            if plugin is not None and plugin.status is PluginStatus.MISSING:
                return _map_plugin_readiness(plugin, capability)
            prereqs = (opt.next_action,) if opt.next_action else ()
            return ReadinessStatus.READY, prereqs, enabled_flag

        if capability.integration_id == "rex_workspace":
            rex = readiness_snapshot.rex_integration
            enabled_flag = bool(plugin.enabled) if plugin is not None else False
            if rex.status is RexIntegrationStatus.READY:
                return ReadinessStatus.READY, (), enabled_flag
            if rex.status is RexIntegrationStatus.UNAVAILABLE:
                return (
                    ReadinessStatus.UNAVAILABLE,
                    (rex.reason or "Rex terminal integration is unavailable.",),
                    enabled_flag,
                )
            prereq = rex.next_action or rex.reason or capability.default_prerequisites[0]
            return ReadinessStatus.NEEDS_SETUP, (prereq,), enabled_flag

        if capability.integration_id == "side_agents_mcp":
            if plugin is not None:
                return _map_plugin_readiness(plugin, capability)
            host = readiness_snapshot.external_host
            if host.status is ExternalHostStatus.READY:
                return ReadinessStatus.READY, (), False
            if host.status is ExternalHostStatus.REVOKED:
                return (
                    ReadinessStatus.NEEDS_AUTH,
                    (host.next_action or "Reattach revoked external host binding.",),
                    False,
                )
            if host.status is ExternalHostStatus.UNAVAILABLE:
                return (
                    ReadinessStatus.UNAVAILABLE,
                    (host.reason or "External host binding is unavailable.",),
                    False,
                )
            prereq = host.next_action or capability.default_prerequisites[0]
            return ReadinessStatus.NEEDS_SETUP, (prereq,), False

        if plugin is not None:
            return _map_plugin_readiness(plugin, capability)
        return (
            ReadinessStatus.NEEDS_AUTH if capability.requires_auth else ReadinessStatus.NEEDS_SETUP,
            capability.default_prerequisites,
            False,
        )

    # No snapshot provided: conservative baseline readiness without blocking actionable suggestions.
    if capability.requires_auth:
        return ReadinessStatus.NEEDS_AUTH, capability.default_prerequisites, False
    return ReadinessStatus.NEEDS_SETUP, capability.default_prerequisites, False


# ---------------------------------------------------------------- context & recommendation


@dataclass(frozen=True, slots=True)
class TaskContext:
    """Current research task context used to answer *"what would help here?"*."""

    question: str = ""
    goal: str = ""
    available_artifacts: tuple[str, ...] = ()
    enabled_integrations: frozenset[str] = frozenset()
    readiness_snapshot: ReadinessSnapshot | Mapping[str, Any] | None = None
    dismissed_integrations: frozenset[str] = frozenset()
    snoozed_integrations: Mapping[str, str | datetime] = field(default_factory=dict)
    platform: str | None = None
    workspace_id: str | None = None
    experimental_catalog: ExperimentalCatalog | None = None
    now: datetime | str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.question, str):
            raise RecommendationValidationError("question must be a string")
        if not isinstance(self.goal, str):
            raise RecommendationValidationError("goal must be a string")
        object.__setattr__(self, "question", scrub_secret_text(self.question).strip())
        object.__setattr__(self, "goal", scrub_secret_text(self.goal).strip())

        if isinstance(self.available_artifacts, (str, bytes)):
            raise RecommendationValidationError("available_artifacts must be a sequence of strings")
        artifacts = tuple(
            scrub_secret_text(str(item)).strip()
            for item in self.available_artifacts
            if isinstance(item, str) and item.strip()
        )
        object.__setattr__(self, "available_artifacts", artifacts)

        if isinstance(self.enabled_integrations, (str, bytes)):
            raise RecommendationValidationError("enabled_integrations must be an iterable of integration IDs")
        enabled = frozenset(normalize_integration_id(item) for item in self.enabled_integrations)
        object.__setattr__(self, "enabled_integrations", enabled)

        if isinstance(self.dismissed_integrations, (str, bytes)):
            raise RecommendationValidationError("dismissed_integrations must be an iterable of integration IDs")
        dismissed = frozenset(normalize_integration_id(item) for item in self.dismissed_integrations)
        object.__setattr__(self, "dismissed_integrations", dismissed)

        if not isinstance(self.snoozed_integrations, Mapping):
            raise RecommendationValidationError("snoozed_integrations must be a mapping of integration_id -> timestamp")
        snoozed: dict[str, str] = {}
        for raw_id, until in self.snoozed_integrations.items():
            norm_id = normalize_integration_id(raw_id)
            snoozed[norm_id] = _format_utc_timestamp(until, f"snoozed_integrations[{raw_id!r}]")
        object.__setattr__(self, "snoozed_integrations", MappingProxyType(snoozed))

        if self.readiness_snapshot is not None and not isinstance(
            self.readiness_snapshot, (ReadinessSnapshot, Mapping)
        ):
            raise RecommendationValidationError(
                "readiness_snapshot must be a ReadinessSnapshot, a Mapping, or None"
            )
        if self.experimental_catalog is not None and not isinstance(
            self.experimental_catalog, ExperimentalCatalog
        ):
            raise RecommendationValidationError("experimental_catalog must be an ExperimentalCatalog or None")
        if self.platform is not None:
            if not isinstance(self.platform, str) or not self.platform.strip():
                raise RecommendationValidationError("platform must be a non-empty string or None")
            object.__setattr__(self, "platform", self.platform.strip().lower())
        if self.workspace_id is not None:
            object.__setattr__(self, "workspace_id", _require_identifier(self.workspace_id, "workspace_id"))
        if self.now is not None:
            object.__setattr__(self, "now", _parse_utc_timestamp(self.now, "now"))

    @property
    def combined_text(self) -> str:
        parts = [part for part in (self.question, self.goal) if part]
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class IntegrationRecommendation:
    """A single contextual integration recommendation gated on explicit owner consent."""

    integration_id: str
    display_name: str
    readiness_status: ReadinessStatus
    one_sentence_rationale: str
    what_researcher_gets_back: str
    prerequisites: tuple[str, ...]
    reversible_disable_command: str
    requires_owner_consent: bool = True
    relevance_score: float = 0.0
    matched_signals: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "integration_id", normalize_integration_id(self.integration_id))
        object.__setattr__(self, "display_name", _require_non_empty(self.display_name, "display_name"))
        if not isinstance(self.readiness_status, ReadinessStatus):
            try:
                object.__setattr__(self, "readiness_status", ReadinessStatus(str(self.readiness_status).lower()))
            except ValueError as exc:
                raise RecommendationValidationError(
                    f"readiness_status must be one of {[s.value for s in ReadinessStatus]}, "
                    f"got {self.readiness_status!r}"
                ) from exc
        object.__setattr__(
            self,
            "one_sentence_rationale",
            validate_one_sentence_rationale(self.one_sentence_rationale),
        )
        object.__setattr__(
            self,
            "what_researcher_gets_back",
            _require_non_empty(self.what_researcher_gets_back, "what_researcher_gets_back"),
        )
        object.__setattr__(
            self,
            "prerequisites",
            _normalize_str_tuple(self.prerequisites, "prerequisites"),
        )
        object.__setattr__(
            self,
            "reversible_disable_command",
            _require_non_empty(self.reversible_disable_command, "reversible_disable_command"),
        )
        if self.requires_owner_consent is not True:
            raise RecommendationValidationError(
                "requires_owner_consent must always be True; recommendations never auto-enable"
            )
        if not isinstance(self.relevance_score, (int, float)) or isinstance(self.relevance_score, bool):
            raise RecommendationValidationError("relevance_score must be a float")
        object.__setattr__(self, "relevance_score", round(float(self.relevance_score), 4))
        object.__setattr__(
            self,
            "matched_signals",
            _normalize_str_tuple(self.matched_signals, "matched_signals"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "integration_id": self.integration_id,
            "display_name": self.display_name,
            "readiness_status": self.readiness_status.value,
            "one_sentence_rationale": self.one_sentence_rationale,
            "what_researcher_gets_back": self.what_researcher_gets_back,
            "prerequisites": list(self.prerequisites),
            "reversible_disable_command": self.reversible_disable_command,
            "requires_owner_consent": True,
            "relevance_score": self.relevance_score,
            "matched_signals": list(self.matched_signals),
        }


# ---------------------------------------------------------------- relevance scoring & rationale synthesis


def _extract_task_focus(context: TaskContext) -> str:
    raw = context.question or context.goal
    if not raw:
        return ""
    # Remove sentence punctuation and collapse whitespace so the snippet stays strictly inside one sentence.
    sanitized = re.sub(r"[.!?\r\n]+", " ", raw)
    sanitized = re.sub(r"\s+", " ", sanitized).strip(" ,;:-'\"")
    words = sanitized.split()
    # Drop leading conversational question starters for cleaner phrasing.
    lead_prefixes = (
        ("can", "we"),
        ("could", "we"),
        ("can", "i"),
        ("could", "i"),
        ("how", "can", "we"),
        ("how", "can", "i"),
        ("how", "do", "we"),
        ("how", "do", "i"),
        ("what", "would", "help", "us"),
        ("what", "would", "help", "me"),
        ("what", "would", "help"),
        ("we", "need", "to"),
        ("i", "need", "to"),
        ("let's",),
        ("lets",),
        ("please",),
    )
    lowered = [w.lower() for w in words]
    for prefix in lead_prefixes:
        plen = len(prefix)
        if tuple(lowered[:plen]) == prefix and len(words) > plen + 2:
            words = words[plen:]
            break
    if len(words) > 9:
        words = words[:9]
    snippet = " ".join(words).strip(" ,;:-'\"")
    if not snippet:
        return ""
    if snippet[0].isupper() and not snippet.split()[0].isupper():
        snippet = snippet[0].lower() + snippet[1:]
    return snippet


def _score_capability(
    capability: IntegrationCapability,
    context: TaskContext,
) -> tuple[float, tuple[str, ...], tuple[str, ...]]:
    """Compute contextual relevance score, matched signal tags, and matched artifact names."""
    text = context.combined_text.lower()
    tokens = set(_TOKEN_RE.findall(text))
    score = 0.0
    signals: list[str] = []
    matched_artifacts: list[str] = []

    phrase_hits = 0
    for phrase in capability.strong_phrases:
        if phrase in text:
            phrase_hits += 1
            signals.append(f"phrase:{phrase}")
    if phrase_hits:
        score += min(0.55 + 0.15 * (phrase_hits - 1), 0.85)

    keyword_hits = 0
    for kw in capability.keywords:
        if kw in tokens or (("-" in kw or " " in kw) and kw in text):
            keyword_hits += 1
            signals.append(f"keyword:{kw}")
    if keyword_hits:
        score += min(0.24 * keyword_hits, 0.60)

    artifact_hits = 0
    for artifact in context.available_artifacts:
        art_lower = artifact.lower()
        for hint in capability.artifact_hints:
            if hint in art_lower:
                artifact_hits += 1
                matched_artifacts.append(artifact)
                signals.append(f"artifact:{hint}")
                break
    if artifact_hits:
        score += min(0.28 * artifact_hits, 0.56)

    # Require at least one signal from the task text if artifacts alone are generic,
    # unless multiple strong artifact matches exist.
    if not text and artifact_hits == 1:
        score = min(score, 0.30)

    return min(score, 1.0), tuple(signals), tuple(matched_artifacts)


def _build_task_specific_rationale(
    capability: IntegrationCapability,
    context: TaskContext,
    matched_artifacts: tuple[str, ...],
) -> str:
    focus = _extract_task_focus(context)
    artifact_ref = ""
    if matched_artifacts:
        clean_artifact = re.sub(r"[!?\r\n]+", "", Path(matched_artifacts[0]).name).strip()
        if clean_artifact:
            artifact_ref = clean_artifact

    if focus and artifact_ref and artifact_ref.lower() not in focus.lower():
        raw = (
            f"Enabling {capability.display_name} {capability.rationale_clause} "
            f"using {artifact_ref} for {focus}."
        )
    elif focus:
        raw = f"Enabling {capability.display_name} {capability.rationale_clause} for {focus}."
    elif artifact_ref:
        raw = f"Enabling {capability.display_name} {capability.rationale_clause} with {artifact_ref}."
    else:
        raw = f"Enabling {capability.display_name} {capability.rationale_clause} for this research task."

    # Keep safely within max length while preserving single-sentence grammar.
    if len(raw) > 280:
        trimmed = raw[:276].rstrip(" ,;:-")
        if not trimmed.endswith("."):
            trimmed += "."
        raw = trimmed
    return validate_one_sentence_rationale(raw)


_READINESS_SORT_RANK: dict[ReadinessStatus, int] = {
    ReadinessStatus.READY: 0,
    ReadinessStatus.NEEDS_SETUP: 1,
    ReadinessStatus.NEEDS_AUTH: 2,
    ReadinessStatus.UNAVAILABLE: 3,
}


def recommend_integrations(
    context: TaskContext,
    *,
    catalogue: Mapping[str, IntegrationCapability] | None = None,
    max_recommendations: int = 2,
    min_relevance: float = 0.40,
    consent_store: RecommendationConsentStore | None = None,
) -> list[IntegrationRecommendation]:
    """Answer *"what would help here?"* with up to ``max_recommendations`` contextual suggestions.

    Skips already-enabled, unavailable/incompatible-platform, dismissed, and actively snoozed
    integrations. Returns ``[]`` when no optional integration genuinely advances the task.
    """
    if not isinstance(context, TaskContext):
        raise RecommendationValidationError("context must be a TaskContext")
    if isinstance(max_recommendations, bool) or not isinstance(max_recommendations, int) or max_recommendations < 0:
        raise RecommendationValidationError("max_recommendations must be a non-negative integer")
    if isinstance(min_relevance, bool) or not isinstance(min_relevance, (int, float)) or not (0.0 <= min_relevance <= 1.0):
        raise RecommendationValidationError("min_relevance must be a float between 0.0 and 1.0")
    if max_recommendations == 0:
        return []
    if not context.combined_text and not context.available_artifacts:
        return []

    cat = catalogue if catalogue is not None else DEFAULT_INTEGRATION_CATALOGUE
    now_dt = context.now if isinstance(context.now, datetime) else _parse_utc_timestamp(_utc_now(), "now")

    enabled: set[str] = {normalize_integration_id(item, cat) for item in context.enabled_integrations}
    dismissed: set[str] = {normalize_integration_id(item, cat) for item in context.dismissed_integrations}
    snoozed: dict[str, datetime] = {
        normalize_integration_id(item, cat): _parse_utc_timestamp(until, "snooze_until")
        for item, until in context.snoozed_integrations.items()
    }

    if consent_store is not None:
        ws = context.workspace_id or "default"
        enabled.update(normalize_integration_id(item, cat) for item in consent_store.enabled_integrations(workspace_id=ws))
        dismissed.update(
            normalize_integration_id(item, cat) for item in consent_store.dismissed_integrations(workspace_id=ws)
        )
        for item, until_iso in consent_store.active_snoozed_integrations(workspace_id=ws, now=now_dt).items():
            norm = normalize_integration_id(item, cat)
            until_dt = _parse_utc_timestamp(until_iso, "snooze_until")
            if norm not in snoozed or until_dt > snoozed[norm]:
                snoozed[norm] = until_dt

    scored_candidates: list[tuple[float, int, str, IntegrationRecommendation]] = []
    for cap in cat.values():
        canonical = cap.integration_id
        if canonical in enabled or canonical in dismissed:
            continue
        snooze_deadline = snoozed.get(canonical)
        if snooze_deadline is not None and snooze_deadline > now_dt:
            continue

        readiness_status, prerequisites, enabled_in_snapshot = evaluate_capability_readiness(
            cap,
            context.readiness_snapshot,
            platform=context.platform,
            experimental_catalog=context.experimental_catalog,
        )
        if enabled_in_snapshot or readiness_status is ReadinessStatus.UNAVAILABLE:
            continue

        score, signals, matched_artifacts = _score_capability(cap, context)
        if score < min_relevance:
            continue

        rationale = _build_task_specific_rationale(cap, context, matched_artifacts)
        rec = IntegrationRecommendation(
            integration_id=canonical,
            display_name=cap.display_name,
            readiness_status=readiness_status,
            one_sentence_rationale=rationale,
            what_researcher_gets_back=cap.what_researcher_gets_back,
            prerequisites=prerequisites,
            reversible_disable_command=cap.reversible_disable_command,
            requires_owner_consent=True,
            relevance_score=score,
            matched_signals=signals,
        )
        scored_candidates.append((score, _READINESS_SORT_RANK[readiness_status], canonical, rec))

    scored_candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [item[3] for item in scored_candidates[:max_recommendations]]


# ---------------------------------------------------------------- consent & audit records


@dataclass(frozen=True, slots=True)
class ConsentDecision:
    """Explicit owner decision for an integration recommendation."""

    integration_id: str
    approved: bool = False
    action: ConsentAction | None = None
    owner_id: str = "owner"
    workspace_id: str = "default"
    decided_at: str = ""
    snooze_until: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "integration_id", normalize_integration_id(self.integration_id))
        if type(self.approved) is not bool:
            raise RecommendationValidationError("approved must be a bool")

        resolved_action: ConsentAction
        if self.action is None:
            resolved_action = ConsentAction.APPROVE if self.approved else ConsentAction.DISMISS
        elif isinstance(self.action, ConsentAction):
            resolved_action = self.action
        else:
            try:
                resolved_action = ConsentAction(str(self.action).lower())
            except ValueError as exc:
                raise RecommendationValidationError(
                    f"action must be one of {[a.value for a in ConsentAction]}, got {self.action!r}"
                ) from exc
        object.__setattr__(self, "action", resolved_action)

        if resolved_action in (ConsentAction.DISMISS, ConsentAction.SNOOZE, ConsentAction.DISABLE) and self.approved:
            raise RecommendationValidationError(
                f"action {resolved_action.value!r} cannot have approved=True"
            )

        object.__setattr__(self, "owner_id", _require_non_empty(self.owner_id, "owner_id"))
        object.__setattr__(self, "workspace_id", _require_identifier(self.workspace_id, "workspace_id"))

        ts = _format_utc_timestamp(self.decided_at, "decided_at") if self.decided_at else _utc_now()
        object.__setattr__(self, "decided_at", ts)

        if resolved_action is ConsentAction.SNOOZE:
            if self.snooze_until is None:
                raise RecommendationValidationError("snooze action requires snooze_until timestamp")
            object.__setattr__(self, "snooze_until", _format_utc_timestamp(self.snooze_until, "snooze_until"))
        elif self.snooze_until is not None:
            object.__setattr__(self, "snooze_until", _format_utc_timestamp(self.snooze_until, "snooze_until"))

        if self.reason is not None:
            clean_reason = scrub_secret_text(str(self.reason)).strip()
            object.__setattr__(self, "reason", clean_reason or None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "integration_id": self.integration_id,
            "approved": self.approved,
            "action": self.action.value if self.action is not None else ConsentAction.DISMISS.value,
            "owner_id": self.owner_id,
            "workspace_id": self.workspace_id,
            "decided_at": self.decided_at,
            "snooze_until": self.snooze_until,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ConsentDecision:
        return cls(
            integration_id=str(raw["integration_id"]),
            approved=bool(raw["approved"]),
            action=ConsentAction(str(raw["action"])),
            owner_id=str(raw.get("owner_id", "owner")),
            workspace_id=str(raw.get("workspace_id", "default")),
            decided_at=str(raw.get("decided_at", "")),
            snooze_until=None if raw.get("snooze_until") is None else str(raw["snooze_until"]),
            reason=None if raw.get("reason") is None else str(raw["reason"]),
        )


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """Append-only audit record for every consent decision, enable, and reversible disable."""

    entry_id: str
    timestamp: str
    workspace_id: str
    integration_id: str
    action: ConsentAction
    owner_id: str
    approved: bool
    previous_state: Mapping[str, Any]
    new_state: Mapping[str, Any]
    reason: str | None = None
    snooze_until: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "timestamp": self.timestamp,
            "workspace_id": self.workspace_id,
            "integration_id": self.integration_id,
            "action": self.action.value,
            "owner_id": self.owner_id,
            "approved": self.approved,
            "previous_state": dict(self.previous_state),
            "new_state": dict(self.new_state),
            "reason": self.reason,
            "snooze_until": self.snooze_until,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AuditEntry:
        return cls(
            entry_id=str(raw["entry_id"]),
            timestamp=str(raw["timestamp"]),
            workspace_id=str(raw["workspace_id"]),
            integration_id=str(raw["integration_id"]),
            action=ConsentAction(str(raw["action"])),
            owner_id=str(raw["owner_id"]),
            approved=bool(raw["approved"]),
            previous_state=dict(raw.get("previous_state", {})),
            new_state=dict(raw.get("new_state", {})),
            reason=None if raw.get("reason") is None else str(raw["reason"]),
            snooze_until=None if raw.get("snooze_until") is None else str(raw["snooze_until"]),
        )


@dataclass(frozen=True, slots=True)
class ActivationOutcome:
    """Result of applying a recommendation after explicit owner consent."""

    integration_id: str
    workspace_id: str
    enabled: bool
    previous_state: Mapping[str, Any]
    decision: ConsentDecision
    reversible_disable_command: str
    persisted: bool
    audit_entry: AuditEntry
    lifecycle_receipt: ActivationReceipt | None = None


@dataclass(frozen=True, slots=True)
class DisableOutcome:
    """Result of instantly disabling an integration and restoring prior state."""

    integration_id: str
    workspace_id: str
    enabled: bool
    previous_state: Mapping[str, Any]
    restored_state: Mapping[str, Any]
    decision: ConsentDecision
    audit_entry: AuditEntry
    lifecycle_receipt: DisableReceipt | None = None


# ---------------------------------------------------------------- durable 0o600 consent store


def _scope_key(workspace_id: str, integration_id: str) -> str:
    return f"{workspace_id}::{integration_id}"


def _empty_store_state() -> dict[str, Any]:
    return {
        "schema": CONSENT_STORE_SCHEMA,
        "integrations": {},
        "audit_log": [],
    }


def _default_integration_state() -> dict[str, Any]:
    return {
        "enabled": False,
        "dismissed": False,
        "snooze_until": None,
    }


def _verify_owner_consent(
    recommendation: IntegrationRecommendation,
    consent: ConsentDecision | None,
) -> ConsentDecision:
    if not isinstance(recommendation, IntegrationRecommendation):
        raise RecommendationValidationError("recommendation must be an IntegrationRecommendation")
    if recommendation.readiness_status is ReadinessStatus.UNAVAILABLE:
        raise IntegrationUnavailableError(
            f"integration {recommendation.integration_id!r} is unavailable and cannot be enabled"
        )
    if consent is None:
        raise OwnerConsentRequiredError(
            f"explicit owner consent is required before enabling {recommendation.integration_id!r}"
        )
    if not isinstance(consent, ConsentDecision):
        raise OwnerConsentRequiredError("consent must be an explicit ConsentDecision")
    if consent.integration_id != recommendation.integration_id:
        raise OwnerConsentRequiredError(
            f"consent for {consent.integration_id!r} does not authorize {recommendation.integration_id!r}"
        )
    if not consent.approved or consent.action is not ConsentAction.APPROVE:
        raise OwnerConsentRequiredError(
            f"owner did not approve enabling {recommendation.integration_id!r} "
            f"(approved={consent.approved}, action={consent.action.value if consent.action else None})"
        )
    return consent


class RecommendationConsentStore:
    """Atomic, symlink-safe (``O_NOFOLLOW``) ``0o600`` JSON store for consent decisions & audit trail."""

    def __init__(self, state_path: Path | str) -> None:
        self._path = Path(state_path)
        self._lock = threading.RLock()
        # Observational initialization: zero disk writes until a decision is persisted.
        self._state: dict[str, Any] = self._load_from_disk()

    @property
    def path(self) -> Path:
        return self._path

    def _load_from_disk(self) -> dict[str, Any]:
        raw_bytes = _read_regular_file_bytes(self._path, "consent store", max_bytes=_store_bytes_max)
        if raw_bytes is None:
            return _empty_store_state()
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConsentStorageError(f"corrupt consent store {self._path}: {exc}") from exc
        if not isinstance(parsed, dict) or parsed.get("schema") != CONSENT_STORE_SCHEMA:
            found = parsed.get("schema") if isinstance(parsed, dict) else type(parsed).__name__
            raise ConsentStorageError(f"unexpected consent store schema in {self._path}: {found}")
        integrations = parsed.get("integrations", {})
        audit_log = parsed.get("audit_log", [])
        if not isinstance(integrations, dict) or not isinstance(audit_log, list):
            raise ConsentStorageError(f"corrupt structure in consent store {self._path}")
        return {
            "schema": CONSENT_STORE_SCHEMA,
            "integrations": copy.deepcopy(integrations),
            "audit_log": copy.deepcopy(audit_log),
        }

    def _persist(self, candidate: Mapping[str, Any]) -> None:
        encoded = (json.dumps(candidate, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(self._path, encoded, mode=0o600, label="consent store")

    def reload(self) -> None:
        """Reload durable consent state from disk."""
        with self._lock:
            self._state = self._load_from_disk()

    @staticmethod
    def _extract_state_snapshot(record: Mapping[str, Any] | None) -> dict[str, Any]:
        if record is None:
            return _default_integration_state()
        return {
            "enabled": bool(record.get("enabled", False)),
            "dismissed": bool(record.get("dismissed", False)),
            "snooze_until": record.get("snooze_until"),
        }

    # ---- mutations

    def record_decision(self, decision: ConsentDecision) -> AuditEntry:
        """Persist a non-enabling decision (``dismiss``, ``snooze``, or ``disable``) with audit trail.

        For ``approve`` decisions, use ``apply_recommendation`` so the consent gate and
        readiness checks are enforced consistently.
        """
        if not isinstance(decision, ConsentDecision):
            raise RecommendationValidationError("decision must be a ConsentDecision")
        if decision.action is ConsentAction.APPROVE:
            raise OwnerConsentRequiredError(
                "use apply_recommendation(recommendation, consent) to approve and enable an integration"
            )
        if decision.action is ConsentAction.DISABLE:
            outcome = self.disable_integration(
                decision.integration_id,
                workspace_id=decision.workspace_id,
                owner_id=decision.owner_id,
                reason=decision.reason or "owner_disabled",
            )
            return outcome.audit_entry

        with self._lock:
            candidate = copy.deepcopy(self._load_from_disk())
            key = _scope_key(decision.workspace_id, decision.integration_id)
            existing = candidate["integrations"].get(key)
            prev_snapshot = self._extract_state_snapshot(existing)

            new_snapshot = dict(prev_snapshot)
            if decision.action is ConsentAction.DISMISS:
                new_snapshot["dismissed"] = True
                new_snapshot["snooze_until"] = None
            elif decision.action is ConsentAction.SNOOZE:
                new_snapshot["dismissed"] = False
                new_snapshot["snooze_until"] = decision.snooze_until

            updated_record = dict(existing) if isinstance(existing, dict) else {
                "workspace_id": decision.workspace_id,
                "integration_id": decision.integration_id,
                "prior_state": copy.deepcopy(prev_snapshot),
            }
            updated_record.update(new_snapshot)
            updated_record["last_decision"] = decision.to_dict()
            candidate["integrations"][key] = updated_record

            audit = AuditEntry(
                entry_id=f"aud-{uuid4().hex}",
                timestamp=decision.decided_at,
                workspace_id=decision.workspace_id,
                integration_id=decision.integration_id,
                action=decision.action,
                owner_id=decision.owner_id,
                approved=False,
                previous_state=prev_snapshot,
                new_state=new_snapshot,
                reason=decision.reason,
                snooze_until=decision.snooze_until,
            )
            candidate["audit_log"].append(audit.to_dict())
            self._persist(candidate)
            self._state = candidate
            return audit

    def dismiss(
        self,
        integration_id: str,
        *,
        workspace_id: str = "default",
        owner_id: str = "owner",
        reason: str | None = None,
    ) -> ConsentDecision:
        """Persist an owner dismissal so the integration is not recommended again."""
        decision = ConsentDecision(
            integration_id=integration_id,
            approved=False,
            action=ConsentAction.DISMISS,
            owner_id=owner_id,
            workspace_id=workspace_id,
            reason=reason,
        )
        self.record_decision(decision)
        return decision

    def snooze(
        self,
        integration_id: str,
        *,
        snooze_until: datetime | str,
        workspace_id: str = "default",
        owner_id: str = "owner",
        reason: str | None = None,
    ) -> ConsentDecision:
        """Persist an owner snooze until ``snooze_until``."""
        decision = ConsentDecision(
            integration_id=integration_id,
            approved=False,
            action=ConsentAction.SNOOZE,
            owner_id=owner_id,
            workspace_id=workspace_id,
            snooze_until=_format_utc_timestamp(snooze_until, "snooze_until"),
            reason=reason,
        )
        self.record_decision(decision)
        return decision

    def apply_recommendation(
        self,
        recommendation: IntegrationRecommendation,
        consent: ConsentDecision | None,
        *,
        workspace_id: str | None = None,
        lifecycle_store: IntegrationLifecycleStore | None = None,
    ) -> ActivationOutcome:
        """Enable a recommended integration strictly after validating explicit owner consent."""
        verified = _verify_owner_consent(recommendation, consent)
        ws = _require_identifier(workspace_id, "workspace_id") if workspace_id is not None else verified.workspace_id

        lifecycle_receipt: ActivationReceipt | None = None
        if lifecycle_store is not None:
            desc = resolve_lifecycle_descriptor(recommendation.integration_id)
            if desc is not None:
                lifecycle_receipt = lifecycle_store.enable_integration(
                    desc.id,
                    ws,
                    owner_confirmed=True,
                    experimental_acknowledged=True,
                )

        with self._lock:
            candidate = copy.deepcopy(self._load_from_disk())
            key = _scope_key(ws, recommendation.integration_id)
            existing = candidate["integrations"].get(key)
            prev_snapshot = self._extract_state_snapshot(existing)
            # Capture prior state before activation so disable_integration restores exact prior flags.
            prior_state = (
                copy.deepcopy(existing["prior_state"])
                if isinstance(existing, dict) and existing.get("enabled") is True and "prior_state" in existing
                else copy.deepcopy(prev_snapshot)
            )

            new_snapshot = {
                "enabled": True,
                "dismissed": False,
                "snooze_until": None,
            }
            candidate["integrations"][key] = {
                "workspace_id": ws,
                "integration_id": recommendation.integration_id,
                **new_snapshot,
                "prior_state": prior_state,
                "last_decision": verified.to_dict(),
            }
            audit = AuditEntry(
                entry_id=f"aud-{uuid4().hex}",
                timestamp=verified.decided_at,
                workspace_id=ws,
                integration_id=recommendation.integration_id,
                action=ConsentAction.APPROVE,
                owner_id=verified.owner_id,
                approved=True,
                previous_state=prev_snapshot,
                new_state=new_snapshot,
                reason=verified.reason,
            )
            candidate["audit_log"].append(audit.to_dict())
            self._persist(candidate)
            self._state = candidate

        return ActivationOutcome(
            integration_id=recommendation.integration_id,
            workspace_id=ws,
            enabled=True,
            previous_state=prev_snapshot,
            decision=verified,
            reversible_disable_command=recommendation.reversible_disable_command,
            persisted=True,
            audit_entry=audit,
            lifecycle_receipt=lifecycle_receipt,
        )

    def disable_integration(
        self,
        integration_id: str,
        *,
        workspace_id: str = "default",
        owner_id: str = "owner",
        reason: str = "owner_disabled",
        lifecycle_store: IntegrationLifecycleStore | None = None,
    ) -> DisableOutcome:
        """Instantly disable an integration, restoring prior state and logging an audit entry."""
        canonical = normalize_integration_id(integration_id)
        ws = _require_identifier(workspace_id, "workspace_id")
        decision = ConsentDecision(
            integration_id=canonical,
            approved=False,
            action=ConsentAction.DISABLE,
            owner_id=owner_id,
            workspace_id=ws,
            reason=reason,
        )

        lifecycle_receipt: DisableReceipt | None = None
        if lifecycle_store is not None:
            desc = resolve_lifecycle_descriptor(canonical)
            if desc is not None:
                lifecycle_receipt = lifecycle_store.disable_integration(
                    desc.id,
                    ws,
                    reason=decision.reason or "owner_disabled",
                )

        with self._lock:
            candidate = copy.deepcopy(self._load_from_disk())
            key = _scope_key(ws, canonical)
            existing = candidate["integrations"].get(key)
            prev_snapshot = self._extract_state_snapshot(existing)

            if isinstance(existing, dict) and isinstance(existing.get("prior_state"), dict):
                restored = {
                    "enabled": False,
                    "dismissed": bool(existing["prior_state"].get("dismissed", False)),
                    "snooze_until": existing["prior_state"].get("snooze_until"),
                }
            else:
                restored = _default_integration_state()

            candidate["integrations"][key] = {
                "workspace_id": ws,
                "integration_id": canonical,
                **restored,
                "prior_state": copy.deepcopy(restored),
                "last_decision": decision.to_dict(),
            }
            audit = AuditEntry(
                entry_id=f"aud-{uuid4().hex}",
                timestamp=decision.decided_at,
                workspace_id=ws,
                integration_id=canonical,
                action=ConsentAction.DISABLE,
                owner_id=decision.owner_id,
                approved=False,
                previous_state=prev_snapshot,
                new_state=restored,
                reason=decision.reason,
            )
            candidate["audit_log"].append(audit.to_dict())
            self._persist(candidate)
            self._state = candidate

        return DisableOutcome(
            integration_id=canonical,
            workspace_id=ws,
            enabled=False,
            previous_state=prev_snapshot,
            restored_state=restored,
            decision=decision,
            audit_entry=audit,
            lifecycle_receipt=lifecycle_receipt,
        )

    # ---- queries

    def is_enabled(self, integration_id: str, *, workspace_id: str = "default") -> bool:
        canonical = normalize_integration_id(integration_id)
        ws = _require_identifier(workspace_id, "workspace_id")
        with self._lock:
            state = self._load_from_disk()
            record = state["integrations"].get(_scope_key(ws, canonical))
            return bool(record.get("enabled", False)) if isinstance(record, dict) else False

    def is_dismissed(self, integration_id: str, *, workspace_id: str = "default") -> bool:
        canonical = normalize_integration_id(integration_id)
        ws = _require_identifier(workspace_id, "workspace_id")
        with self._lock:
            state = self._load_from_disk()
            record = state["integrations"].get(_scope_key(ws, canonical))
            return bool(record.get("dismissed", False)) if isinstance(record, dict) else False

    def is_snoozed(
        self,
        integration_id: str,
        *,
        workspace_id: str = "default",
        now: datetime | str | None = None,
    ) -> bool:
        canonical = normalize_integration_id(integration_id)
        ws = _require_identifier(workspace_id, "workspace_id")
        now_dt = _parse_utc_timestamp(now, "now") if now is not None else _parse_utc_timestamp(_utc_now(), "now")
        with self._lock:
            state = self._load_from_disk()
            record = state["integrations"].get(_scope_key(ws, canonical))
            if not isinstance(record, dict) or not record.get("snooze_until"):
                return False
            until_dt = _parse_utc_timestamp(str(record["snooze_until"]), "snooze_until")
            return until_dt > now_dt

    def get_decision(
        self,
        integration_id: str,
        *,
        workspace_id: str = "default",
    ) -> ConsentDecision | None:
        canonical = normalize_integration_id(integration_id)
        ws = _require_identifier(workspace_id, "workspace_id")
        with self._lock:
            state = self._load_from_disk()
            record = state["integrations"].get(_scope_key(ws, canonical))
            if not isinstance(record, dict) or not isinstance(record.get("last_decision"), dict):
                return None
            return ConsentDecision.from_dict(record["last_decision"])

    def enabled_integrations(self, *, workspace_id: str = "default") -> frozenset[str]:
        ws = _require_identifier(workspace_id, "workspace_id")
        with self._lock:
            state = self._load_from_disk()
            return frozenset(
                str(rec["integration_id"])
                for rec in state["integrations"].values()
                if isinstance(rec, dict) and rec.get("workspace_id") == ws and rec.get("enabled") is True
            )

    def dismissed_integrations(self, *, workspace_id: str = "default") -> frozenset[str]:
        ws = _require_identifier(workspace_id, "workspace_id")
        with self._lock:
            state = self._load_from_disk()
            return frozenset(
                str(rec["integration_id"])
                for rec in state["integrations"].values()
                if isinstance(rec, dict) and rec.get("workspace_id") == ws and rec.get("dismissed") is True
            )

    def active_snoozed_integrations(
        self,
        *,
        workspace_id: str = "default",
        now: datetime | str | None = None,
    ) -> dict[str, str]:
        ws = _require_identifier(workspace_id, "workspace_id")
        now_dt = _parse_utc_timestamp(now, "now") if now is not None else _parse_utc_timestamp(_utc_now(), "now")
        active: dict[str, str] = {}
        with self._lock:
            state = self._load_from_disk()
            for rec in state["integrations"].values():
                if not isinstance(rec, dict) or rec.get("workspace_id") != ws:
                    continue
                until = rec.get("snooze_until")
                if not until:
                    continue
                until_dt = _parse_utc_timestamp(str(until), "snooze_until")
                if until_dt > now_dt:
                    active[str(rec["integration_id"])] = _format_utc_timestamp(until_dt, "snooze_until")
        return active

    def audit_trail(
        self,
        *,
        workspace_id: str | None = None,
        integration_id: str | None = None,
    ) -> tuple[AuditEntry, ...]:
        ws = _require_identifier(workspace_id, "workspace_id") if workspace_id is not None else None
        canonical = normalize_integration_id(integration_id) if integration_id is not None else None
        with self._lock:
            state = self._load_from_disk()
            rows = [AuditEntry.from_dict(raw) for raw in state["audit_log"]]
        if ws is not None:
            rows = [row for row in rows if row.workspace_id == ws]
        if canonical is not None:
            rows = [row for row in rows if row.integration_id == canonical]
        return tuple(rows)


# ---------------------------------------------------------------- top-level consent-gated operations


def apply_recommendation(
    recommendation: IntegrationRecommendation,
    consent: ConsentDecision | None = None,
    *,
    store: RecommendationConsentStore | None = None,
    workspace_id: str | None = None,
    lifecycle_store: IntegrationLifecycleStore | None = None,
) -> ActivationOutcome:
    """Apply a contextual recommendation strictly after explicit owner consent.

    Always fails closed with ``OwnerConsentRequiredError`` when ``consent`` is ``None``,
    ``consent.approved`` is ``False``, ``consent.action`` is not ``approve``, or
    ``consent.integration_id`` does not match ``recommendation.integration_id``.
    """
    verified = _verify_owner_consent(recommendation, consent)
    if store is not None:
        return store.apply_recommendation(
            recommendation,
            verified,
            workspace_id=workspace_id,
            lifecycle_store=lifecycle_store,
        )

    ws = _require_identifier(workspace_id, "workspace_id") if workspace_id is not None else verified.workspace_id
    lifecycle_receipt: ActivationReceipt | None = None
    if lifecycle_store is not None:
        desc = resolve_lifecycle_descriptor(recommendation.integration_id)
        if desc is not None:
            lifecycle_receipt = lifecycle_store.enable_integration(
                desc.id,
                ws,
                owner_confirmed=True,
                experimental_acknowledged=True,
            )

    prev_snapshot = _default_integration_state()
    new_snapshot = {"enabled": True, "dismissed": False, "snooze_until": None}
    audit = AuditEntry(
        entry_id=f"aud-{uuid4().hex}",
        timestamp=verified.decided_at,
        workspace_id=ws,
        integration_id=recommendation.integration_id,
        action=ConsentAction.APPROVE,
        owner_id=verified.owner_id,
        approved=True,
        previous_state=prev_snapshot,
        new_state=new_snapshot,
        reason=verified.reason,
    )
    return ActivationOutcome(
        integration_id=recommendation.integration_id,
        workspace_id=ws,
        enabled=True,
        previous_state=prev_snapshot,
        decision=verified,
        reversible_disable_command=recommendation.reversible_disable_command,
        persisted=False,
        audit_entry=audit,
        lifecycle_receipt=lifecycle_receipt,
    )


def disable_integration(
    integration_id: str,
    *,
    store: RecommendationConsentStore,
    workspace_id: str = "default",
    owner_id: str = "owner",
    reason: str = "owner_disabled",
    lifecycle_store: IntegrationLifecycleStore | None = None,
) -> DisableOutcome:
    """Instantly disable an integration via ``store``, restoring prior state and logging an audit trail."""
    if not isinstance(store, RecommendationConsentStore):
        raise RecommendationValidationError("store must be a RecommendationConsentStore")
    return store.disable_integration(
        integration_id,
        workspace_id=workspace_id,
        owner_id=owner_id,
        reason=reason,
        lifecycle_store=lifecycle_store,
    )
