"""Engine-independent declarations for the engine-v2 plugin fixture boundary."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TypeAlias

__all__ = (
    "MAX_CONTEXT_CHARS",
    "MAX_PAYLOAD_BYTES",
    "SYNTH_API",
    "Activation",
    "ApprovalTier",
    "ContractError",
    "CursorSpec",
    "Density",
    "EntrypointSpec",
    "ObserverSpec",
    "Health",
    "JsonObject",
    "JsonValue",
    "Lifecycle",
    "Manifest",
    "PanelSpec",
    "Permission",
    "Pin",
    "PrimitiveKind",
    "Refusal",
    "RefusalCode",
    "SourceBounds",
    "SourceSpec",
    "ToolReceipt",
    "ToolSpec",
    "ToolVerb",
    "Transport",
    "ViewSpec",
)

JsonValue: TypeAlias = "None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]"
JsonObject: TypeAlias = dict[str, JsonValue]

SYNTH_API = 1
MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_CONTEXT_CHARS = 512


class Activation(StrEnum):
    ALWAYS = "always"
    DEFAULT_ON = "default_on"
    WORKSPACE_DETECT = "workspace_detect"
    EXPLICIT = "explicit"


class Permission(StrEnum):
    UNIX_SOCKET = "unix_socket"
    NETWORK = "network"
    SUBPROCESS = "subprocess"
    WORKSPACE_READ = "workspace_read"
    PAID_SPEND = "paid_spend"
    UI_SLOTS = "ui_slots"
    REX_SPLITS = "rex_splits"
    # Docker socket and CLI, granted only to an owner-approved launch's spawn (SYN-6431).
    DOCKER = "docker"
    # A host build lane (its client and service socket), granted only to an owner-approved
    # launch's spawn. The lane's service runs the requested argv on the host, unsandboxed.
    BUILD_LANE = "build_lane"



# What an approval card must disclose when the approved call carries the permission (SYN-6431).
PERMISSION_DISCLOSURES = {
    Permission.DOCKER: "runs containers via Docker",
    Permission.BUILD_LANE: "runs host commands via the build lane",
}

class Lifecycle(StrEnum):
    DISCOVERED = "discovered"
    VALIDATED = "validated"
    MOUNTED = "mounted"
    ACTIVE = "active"
    DEGRADED = "degraded"
    UNMOUNTED = "unmounted"


class Health(StrEnum):
    CONNECTED = "connected"
    STALE = "stale"
    IN_DOUBT = "in_doubt"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


class SourceProducer(StrEnum):
    """What a source's local endpoint produces beyond its display state. Absence: nothing."""

    GLYPH = "glyph"


class Transport(StrEnum):
    LATEST_VALUE = "latest_value"
    OFFSET_APPEND = "offset_append"


class Density(StrEnum):
    COMPACT = "compact"
    STANDARD = "standard"
    FULL = "full"


class PrimitiveKind(StrEnum):
    PILL = "pill"
    PROGRESS = "progress"
    METRICS = "metrics"
    TABLE = "table"
    SERIES = "series"
    HEATMAP = "heatmap"
    SCATTER = "scatter"
    DIFF = "diff"
    LOG_TAIL = "log_tail"
    CARD = "card"


class ApprovalTier(StrEnum):
    READ = "read"
    MUTATE = "mutate"
    PAID_SPEND = "paid_spend"


class RefusalCode(StrEnum):
    MANIFEST_INVALID = "manifest_invalid"
    API_VERSION = "api_version"
    DIALECT_UNKNOWN = "dialect_unknown"
    DIALECT_VERSION = "dialect_version"
    SCHEMA_INVALID = "schema_invalid"
    PAYLOAD_INVALID = "payload_invalid"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    OFFSET_MISMATCH = "offset_mismatch"
    SEQUENCE_STALE = "sequence_stale"
    DUPLICATE_PLUGIN = "duplicate_plugin"
    NOT_FOUND = "not_found"
    INACTIVE = "inactive"
    PERMISSION_DENIED = "permission_denied"
    APPROVAL_REQUIRED = "approval_required"
    CALLBACK_FAILED = "callback_failed"
    CALLBACK_TIMEOUT = "callback_timeout"
    CALLBACK_CANCELLED = "callback_cancelled"
    CALLBACK_BUSY = "callback_busy"
    CALLBACK_BUDGET = "callback_budget"
    CALLBACK_REAP_FAILED = "callback_reap_failed"
    OUTPUT_INVALID = "output_invalid"


@dataclass(frozen=True, slots=True)
class Refusal:
    code: RefusalCode
    plugin: str
    subject: str
    detail: str
    expected: str | int | None = None
    actual: str | int | None = None


class ContractError(ValueError):
    def __init__(self, refusal: Refusal) -> None:
        self.refusal = refusal
        super().__init__(
            f"{refusal.code.value} for {refusal.plugin}/{refusal.subject}: {refusal.detail}"
        )


@dataclass(frozen=True, slots=True)
class SourceBounds:
    max_payload_bytes: int
    max_tail_bytes: int | None


@dataclass(frozen=True, slots=True)
class SourceSpec:
    id: str
    dialect: str
    dialect_version: int
    schema_ref: str
    transport: Transport
    bounds: SourceBounds
    producer: SourceProducer | None = None


@dataclass(frozen=True, slots=True)
class PanelSpec:
    id: str
    sources: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CursorSpec:
    id: str
    schema_ref: str


@dataclass(frozen=True, slots=True)
class ViewSpec:
    id: str
    panel: str
    density: Density
    primitive: PrimitiveKind
    emits: tuple[str, ...]
    consumes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ToolVerb:
    id: str
    approval: ApprovalTier
    input_schema_ref: str
    output_schema_ref: str


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    verbs: tuple[ToolVerb, ...]


@dataclass(frozen=True, slots=True)
class EntrypointSpec:
    skill: str | None
    context: str | None
    renderer: str | None
    tool: str | None


@dataclass(frozen=True, slots=True)
class ObserverSpec:
    """The pack module that turns one launched run's files into Glyph records.

    The host starts it as ``python -I -m <module> <run> <endpoint> --expected-run <id>
    --timeout-seconds <n> <options>`` for a request that names ``algorithm``.
    """

    algorithm: str
    module: str
    options: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Manifest:
    id: str
    version: str
    synth_api: int
    activation: Activation
    permissions: frozenset[Permission]
    entrypoints: EntrypointSpec
    sources: tuple[SourceSpec, ...]
    panels: tuple[PanelSpec, ...]
    cursors: tuple[CursorSpec, ...]
    views: tuple[ViewSpec, ...]
    tool: ToolSpec | None
    observers: tuple[ObserverSpec, ...] = ()


@dataclass(frozen=True, slots=True)
class Pin:
    source_id: str
    view_id: str


@dataclass(frozen=True, slots=True)
class ToolReceipt:
    result: JsonObject
    pin: Pin | None = None
