"""Public Python Plugin SDK contract types, enums, and semantic version helpers (SUB-594).

This module defines the stable public contract surface for Synth Code plugins
with zero dependencies on the internal fixture SDK (`_sdk`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TypeAlias

__all__ = (
    "CONTRACT_SCHEMA_VERSION",
    "MAX_DECLARATIONS",
    "MAX_MANIFEST_BYTES",
    "MAX_PAYLOAD_BYTES",
    "PUBLIC_SDK_API_VERSION",
    "ActivationMode",
    "AgentDiscoveryContract",
    "AgentRoleContract",
    "ApprovalTier",
    "Capability",
    "ClientSurface",
    "ComputeMode",
    "DataSourceContract",
    "DependencySpec",
    "EvaluatorContract",
    "GrantRequestSpec",
    "JsonObject",
    "JsonValue",
    "McpSurfaceContract",
    "PlatformTarget",
    "PluginKind",
    "PluginManifest",
    "PolicyConstraintContract",
    "PolicyEffect",
    "ProjectionContract",
    "SdkErrorCode",
    "SdkValidationError",
    "SemVer",
    "ServiceContract",
    "ServiceRequirementContract",
    "SettingsSchemaSpec",
    "SkillContract",
    "ToolContract",
    "TransportMode",
    "TriggerContract",
    "ViewContract",
    "ViewDensity",
    "ViewPrimitive",
    "WorkflowContract",
    "WorkspaceAccess",
    "parse_semver",
    "validate_version_range",
    "version_satisfies",
)

JsonValue: TypeAlias = (
    "None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]"
)
JsonObject: TypeAlias = dict[str, JsonValue]

PUBLIC_SDK_API_VERSION = 1
CONTRACT_SCHEMA_VERSION = "synth-plugin-sdk/v1"
MAX_MANIFEST_BYTES = 128 * 1024
MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_DECLARATIONS = 64

_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_RANGE_CLAUSE_RE = re.compile(
    r"^(>=|<=|!=|==|>|<|\^|~)?\s*((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))$"
)

class PluginKind(StrEnum):
    DATA_ONLY = "data_only"
    BACKEND_ONLY = "backend_only"
    MULTI_CLIENT = "multi_client"


class ActivationMode(StrEnum):
    EXPLICIT = "explicit"
    WORKSPACE_DETECT = "workspace_detect"
    DEFAULT_ON = "default_on"
    ALWAYS = "always"


class Capability(StrEnum):
    WORKSPACE_READ = "workspace_read"
    WORKSPACE_WRITE = "workspace_write"
    UI_SLOTS = "ui_slots"
    NETWORK = "network"
    COMPUTE_REQUEST = "compute_request"
    SUBPROCESS = "subprocess"
    SECRETS_REF = "secrets_ref"
    EVENT_SUBSCRIBE = "event_subscribe"
    AGENT_MESSAGE = "agent_message"
    EVALUATION_RUN = "evaluation_run"
    WORKFLOW_RUN = "workflow_run"
    POLICY_NARROW = "policy_narrow"
    HARNESS_SERVICE = "harness_service"


class WorkspaceAccess(StrEnum):
    NONE = "none"
    READ_ONLY = "read_only"
    READ_WRITE = "read_write"


class ComputeMode(StrEnum):
    DISABLED = "disabled"
    ON_REQUEST = "on_request"
    AUTO_BOUNDED = "auto_bounded"


class ApprovalTier(StrEnum):
    READ = "read"
    MUTATE = "mutate"
    PAID_SPEND = "paid_spend"
    EXEC = "exec"


class ClientSurface(StrEnum):
    HEADLESS = "headless"
    TUI = "tui"
    DESKTOP = "desktop"
    PILL = "pill"
    REX = "rex"
    GLYPH = "glyph"


class PlatformTarget(StrEnum):
    DARWIN_ARM64 = "darwin-arm64"
    DARWIN_X86_64 = "darwin-x86_64"
    LINUX_ARM64 = "linux-arm64"
    LINUX_X86_64 = "linux-x86_64"
    ANY = "any"


class TransportMode(StrEnum):
    LATEST_VALUE = "latest_value"
    OFFSET_APPEND = "offset_append"


class ViewPrimitive(StrEnum):
    CARD = "card"
    TABLE = "table"
    SERIES = "series"
    METRICS = "metrics"
    PILL = "pill"
    PROGRESS = "progress"
    HEATMAP = "heatmap"
    SCATTER = "scatter"
    DIFF = "diff"
    LOG_TAIL = "log_tail"


class ViewDensity(StrEnum):
    COMPACT = "compact"
    STANDARD = "standard"
    FULL = "full"


class PolicyEffect(StrEnum):
    """Policy extensions may ONLY narrow runtime grants, never widen them."""

    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"
    LIMIT = "limit"


class SdkErrorCode(StrEnum):
    MANIFEST_INVALID = "manifest_invalid"
    SCHEMA_INVALID = "schema_invalid"
    INPUT_INVALID = "input_invalid"
    OUTPUT_INVALID = "output_invalid"
    API_INCOMPATIBLE = "api_incompatible"
    DEPENDENCY_INVALID = "dependency_invalid"
    CAPABILITY_UNKNOWN = "capability_unknown"
    PERMISSION_DENIED = "permission_denied"
    POLICY_WIDENING_FORBIDDEN = "policy_widening_forbidden"
    PRIVATE_SDK_FORBIDDEN = "private_sdk_forbidden"
    DUPLICATE_HOOK = "duplicate_hook"
    RELOAD_FAILED = "reload_failed"
    UNDO_UNAVAILABLE = "undo_unavailable"
    EXECUTION_REFUSED = "execution_refused"


class SdkValidationError(ValueError):
    """Precise, structured error raised at public SDK validation boundaries."""

    def __init__(
        self,
        code: SdkErrorCode,
        plugin_id: str,
        field: str,
        detail: str,
        *,
        line: int | None = None,
        expected: str | int | None = None,
        actual: str | int | None = None,
    ) -> None:
        self.code = code
        self.plugin_id = plugin_id
        self.field = field
        self.detail = detail
        self.line = line
        self.expected = expected
        self.actual = actual
        loc = f"{plugin_id}/{field}"
        if line is not None:
            loc = f"{loc} (line {line})"
        super().__init__(f"[{code.value}] {loc}: {detail}")

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code.value,
            "plugin_id": self.plugin_id,
            "field": self.field,
            "detail": self.detail,
            "line": self.line,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True, slots=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


def parse_semver(raw: str, *, plugin_id: str = "<unknown>", field: str = "version") -> SemVer:
    if not isinstance(raw, str):
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            field,
            f"expected semantic version string, got {type(raw).__name__}",
        )
    match = _SEMVER_RE.fullmatch(raw)
    if match is None:
        raise SdkValidationError(
            SdkErrorCode.MANIFEST_INVALID,
            plugin_id,
            field,
            f"invalid semantic version {raw!r}; expected major.minor.patch",
            actual=raw,
        )
    return SemVer(int(match.group(1)), int(match.group(2)), int(match.group(3)))


def validate_version_range(
    spec: str, *, plugin_id: str = "<unknown>", field: str = "version_range"
) -> tuple[tuple[str, SemVer], ...]:
    if not isinstance(spec, str) or not spec.strip():
        raise SdkValidationError(
            SdkErrorCode.DEPENDENCY_INVALID,
            plugin_id,
            field,
            "version range must be a non-empty string",
        )
    clauses: list[tuple[str, SemVer]] = []
    for raw_clause in spec.split(","):
        clause = raw_clause.strip()
        match = _RANGE_CLAUSE_RE.fullmatch(clause)
        if match is None:
            raise SdkValidationError(
                SdkErrorCode.DEPENDENCY_INVALID,
                plugin_id,
                field,
                f"invalid version constraint clause {clause!r}",
                actual=spec,
            )
        op = match.group(1) or "=="
        ver = parse_semver(match.group(2), plugin_id=plugin_id, field=field)
        clauses.append((op, ver))
    return tuple(clauses)


def version_satisfies(version: str | SemVer, range_spec: str) -> bool:
    actual = parse_semver(version) if isinstance(version, str) else version
    clauses = validate_version_range(range_spec)
    for op, bound in clauses:
        if op == "==" and actual != bound:
            return False
        if op == "!=" and actual == bound:
            return False
        if op == ">=" and actual < bound:
            return False
        if op == "<=" and actual > bound:
            return False
        if op == ">" and actual <= bound:
            return False
        if op == "<" and actual >= bound:
            return False
        if op == "^":
            upper = (
                SemVer(bound.major + 1, 0, 0)
                if bound.major > 0
                else (
                    SemVer(0, bound.minor + 1, 0)
                    if bound.minor > 0
                    else SemVer(0, 0, bound.patch + 1)
                )
            )
            if not (bound <= actual < upper):
                return False
        if op == "~":
            upper = SemVer(bound.major, bound.minor + 1, 0)
            if not (bound <= actual < upper):
                return False
    return True


# ---------------------------------------------------------------------------
# Public SDK contract declarations (11 contract surfaces + manifest envelope)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DependencySpec:
    package_id: str
    version_range: str
    optional: bool = False
    interface_version: int | None = None


@dataclass(frozen=True, slots=True)
class SettingsSchemaSpec:
    defaults: Mapping[str, JsonValue]
    schema: JsonObject


@dataclass(frozen=True, slots=True)
class GrantRequestSpec:
    capabilities: frozenset[Capability]
    workspace_access: WorkspaceAccess = WorkspaceAccess.NONE
    network: bool = False
    compute_mode: ComputeMode = ComputeMode.DISABLED
    max_seeds: int | None = None
    max_steps: int | None = None
    max_compute_usd: float | None = None


@dataclass(frozen=True, slots=True)
class ServiceContract:
    """1. Typed versioned service provided or consumed across plugin boundaries."""

    id: str
    interface: str
    version: int
    methods: tuple[str, ...]
    input_schema_ref: str
    output_schema_ref: str
    scope: str = "project"
    optional: bool = False


@dataclass(frozen=True, slots=True)
class ServiceRequirementContract:
    """An interface this plugin calls, whichever installed package provides it."""

    interface: str
    version_range: str
    scope: str = "project"
    optional: bool = False
    provider: str | None = None


@dataclass(frozen=True, slots=True)
class AgentRoleContract:
    """2. User-defined or system agent role contract."""

    id: str
    display_name: str
    purpose: str
    context_sources: tuple[str, ...]
    context_budget_tokens: int
    skills: tuple[str, ...]
    wake_conditions: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    message_targets: tuple[str, ...]
    denied_actions: tuple[str, ...] = ()
    delegation_limit: int = 0


@dataclass(frozen=True, slots=True)
class ToolContract:
    """3. Schema-checked typed tool contract."""

    id: str
    name: str
    description: str
    approval: ApprovalTier
    input_schema_ref: str
    output_schema_ref: str
    compute_exposure: str = "none"
    aliases: tuple[str, ...] = ()
    intents: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillContract:
    """4. Declarative skill document contract."""

    id: str
    path: str
    audience: str
    description: str
    uri: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None
    references: tuple[str, ...] = ()
    reference_digests: Mapping[str, str] = field(default_factory=dict)
    reference_sizes: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AgentDiscoveryContract:
    """Opt-in `[agent]` discovery metadata for natural-language tool routing."""

    summary: str
    intents: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    default_skill: str | None = None


@dataclass(frozen=True, slots=True)
class McpSurfaceContract:
    """Opt-in `[mcp]` export surface declarations for agent-usable plugins."""

    tools: tuple[str, ...] = ()
    docs: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    ui_apps: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()
    expose: bool = False


@dataclass(frozen=True, slots=True)
class DataSourceContract:
    """5. Typed evidence/telemetry data source contract."""

    id: str
    dialect: str
    dialect_version: int
    schema_ref: str
    transport: TransportMode
    max_payload_bytes: int
    max_tail_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class ViewContract:
    """6. Declarative multi-client view contract with explicit text/pill fallbacks."""

    id: str
    title: str
    source_id: str
    primitive: ViewPrimitive
    density: ViewDensity
    surfaces: tuple[ClientSurface, ...]
    text_fallback: str
    pill_summary_template: str | None = None
    fields: tuple[str, ...] = ()
    units: Mapping[str, str] = ()  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class TriggerContract:
    """7. Bounded, deduplicated event trigger contract."""

    id: str
    event_type: str
    target_roles: tuple[str, ...]
    filter_fields: tuple[str, ...] = ()
    cooldown_seconds: int = 0
    max_concurrency: int = 1
    dedupe_key_fields: tuple[str, ...] = ("event_id",)


@dataclass(frozen=True, slots=True)
class WorkflowContract:
    """8. Resumable typed workflow graph contract."""

    id: str
    steps: tuple[str, ...]
    input_schema_ref: str
    output_schema_ref: str
    max_steps: int = 100
    max_seeds: int = 12
    resumable: bool = True


@dataclass(frozen=True, slots=True)
class EvaluatorContract:
    """9. Swappable matched-comparison evaluator contract."""

    id: str
    metric_names: tuple[str, ...]
    pairing_keys: tuple[str, ...]
    estimator: str
    confidence_level: float
    min_pairs: int
    input_schema_ref: str
    output_schema_ref: str


@dataclass(frozen=True, slots=True)
class ProjectionContract:
    """10. Deterministic replayable state projection contract."""

    id: str
    source_events: tuple[str, ...]
    state_schema_ref: str
    deterministic_replay: bool = True


@dataclass(frozen=True, slots=True)
class PolicyConstraintContract:
    """11. Narrowing-only policy constraint contract."""

    id: str
    target_capability: Capability
    effect: PolicyEffect
    reason: str
    max_budget_usd: float | None = None
    max_seeds: int | None = None
    max_steps: int | None = None


@dataclass(frozen=True, slots=True)
class PluginManifest:
    id: str
    version: str
    sdk_api: int
    min_host_version: str
    kind: PluginKind
    activation: ActivationMode
    description: str
    author: str
    entrypoint: str | None
    surfaces: tuple[ClientSurface, ...]
    platforms: tuple[PlatformTarget, ...]
    dependencies: tuple[DependencySpec, ...]
    grants: GrantRequestSpec
    settings: SettingsSchemaSpec | None
    services: tuple[ServiceContract, ...]
    requires: tuple[ServiceRequirementContract, ...]
    agents: tuple[AgentRoleContract, ...]
    tools: tuple[ToolContract, ...]
    skills: tuple[SkillContract, ...]
    data_sources: tuple[DataSourceContract, ...]
    views: tuple[ViewContract, ...]
    triggers: tuple[TriggerContract, ...]
    workflows: tuple[WorkflowContract, ...]
    evaluators: tuple[EvaluatorContract, ...]
    projections: tuple[ProjectionContract, ...]
    policies: tuple[PolicyConstraintContract, ...]
    schemas: Mapping[str, JsonObject]
    agent: AgentDiscoveryContract | None = None
    mcp: McpSurfaceContract | None = None

    @property
    def executable(self) -> bool:
        return self.entrypoint is not None

    def supports_host_version(self, host_version: str) -> bool:
        """Return True iff host_version satisfies this manifest's min_host_version."""
        return parse_semver(host_version, plugin_id=self.id, field="host_version") >= parse_semver(
            self.min_host_version, plugin_id=self.id, field="min_host_version"
        )

