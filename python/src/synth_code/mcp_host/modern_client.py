"""2026-07-28 stateless MCP client helpers: Server Card, `server/discover`, MCP Tasks, and MRTR.

Implements ADR-001 §4 / §8.3 (`MCP03`, `MCP04`) with SynthStyle fail-closed validation:
- Server Card (`/.well-known/mcp/server-card.json`) parser & URL validation.
- `server/discover` negotiation with `public` vs `private` cache scoping and deterministic tool ordering.
- Redesigned MCP Tasks client (`tasks/get`, `tasks/update`, `tasks/cancel`); explicitly refuses
  superseded `tasks/result`, preserves `(attempt, generation)` fences, `execution_status` vs
  `cleanup_status`, `in_doubt` on outbound timeout, and `measured` vs `unavailable` cost states.
- Stateless MRTR (`resultType: "input_required"`, `inputRequests`, `inputResponses`, `requestState`)
  routed to Synth Code host approval/decision prompts without ever bypassing host policy or WriteGuard.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final
from urllib.parse import urlsplit, urlunsplit

import httpx

from .mrtr import (
    DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS,
    MrtrContinuation,
    MrtrDecision,
    MrtrHandler,
    MrtrInputRequest,
    MrtrPrompt,
    format_mrtr_text_fallback,
)
from .refusal import Code, McpRefusal, Stage
from .registry import ServerDef, classify, policy_for
from .wire_compat import (
    DISCOVER_KNOWN_KEYS,
    SERVER_CARD_KNOWN_KEYS,
    check_deprecations,
    check_known_keys,
    extract_cache_scope,
    extract_discover_version,
    extract_extensions,
    extract_knowledge_bundle_digest,
    extract_server_card_auth,
    extract_server_card_endpoint,
    extract_server_card_info,
    extract_server_card_ontology,
    extract_server_card_openresearch,
    extract_server_card_version,
    extract_tools_digest,
)

__all__ = (
    "CACHE_SCOPE_PRIVATE",
    "CACHE_SCOPE_PUBLIC",
    "DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS",
    "MCP_PROTOCOL_VERSION_20250618",
    "MCP_PROTOCOL_VERSION_20251125",
    "MCP_PROTOCOL_VERSION_20260728",
    "MIN_TASK_RECEIPT_RETENTION_HOURS",
    "SERVER_CARD_WELL_KNOWN_PATH",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "CostMeasurement",
    "CostState",
    "DeterministicToolCache",
    "DiscoverResult",
    "McpTasksClient",
    "MrtrContinuation",
    "MrtrDecision",
    "MrtrHandler",
    "MrtrInputRequest",
    "MrtrPrompt",
    "ServerCard",
    "TaskCancelReceipt",
    "TaskSnapshot",
    "TaskUpdateReceipt",
    "fetch_server_card",
    "format_mrtr_text_fallback",
    "negotiate_discover",
    "parse_server_card",
    "server_card_url",
)

MCP_PROTOCOL_VERSION_20260728: Final = "2026-07-28"
MCP_PROTOCOL_VERSION_20251125: Final = "2025-11-25"
MCP_PROTOCOL_VERSION_20250618: Final = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS: Final = frozenset(
    {MCP_PROTOCOL_VERSION_20260728, MCP_PROTOCOL_VERSION_20251125, MCP_PROTOCOL_VERSION_20250618}
)
SERVER_CARD_WELL_KNOWN_PATH: Final = "/.well-known/mcp/server-card.json"
CACHE_SCOPE_PUBLIC: Final = "public"
CACHE_SCOPE_PRIVATE: Final = "private"
_CACHE_SCOPES: Final = frozenset({CACHE_SCOPE_PUBLIC, CACHE_SCOPE_PRIVATE})
MIN_TASK_RECEIPT_RETENTION_HOURS: Final = 24
_SHA256_RE: Final = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
_SAFE_SLUG_RE: Final = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_EXECUTION_STATUSES: Final = frozenset(
    {"prepared", "submitted", "queued", "running", "succeeded", "failed", "cancelled", "in_doubt"}
)
_CLEANUP_STATUSES: Final = frozenset({"not_needed", "pending", "cleaned", "failed", "in_doubt"})
_DEPRECATED_CAPABILITIES: Final = frozenset({"sampling", "roots", "legacy_sse"})
_SERVER_CARD_KEYS: Final = SERVER_CARD_KNOWN_KEYS
_DISCOVER_KEYS: Final = DISCOVER_KNOWN_KEYS


class CostState(StrEnum):
    MEASURED = "measured"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class CostMeasurement:
    """Explicit measured-vs-unavailable cost value (missing measurement is never 0).

    Accepts both the canonical `synth.ontology` wire keys (`state`, `unit`, `amount`,
    `unavailable_reason`) and the legacy local `usd_micros` key while preserving strict
    unknown-field rejection and `missing_measurement_coercion` enforcement.
    """

    state: CostState
    usd_micros: int | None = None
    unavailable_reason: str | None = None
    unit: str = "usd_micros"

    @property
    def amount(self) -> int | None:
        return self.usd_micros

    @classmethod
    def from_wire(cls, raw: object, *, field_name: str = "cost") -> CostMeasurement:
        if not isinstance(raw, Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{field_name} must be an object")
        allowed = {"state", "usd_micros", "unit", "amount", "unavailable_reason"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{field_name} has unknown fields: {', '.join(unknown)}")
        has_legacy = "usd_micros" in raw
        has_canonical = "amount" in raw or "unit" in raw
        if has_legacy and has_canonical:
            raise McpRefusal(
                Code.TRANSPORT_FAILED,
                Stage.RESULT,
                f"{field_name} must not mix legacy 'usd_micros' with canonical 'unit'/'amount'",
            )
        state_raw = raw.get("state")
        if state_raw not in (CostState.MEASURED.value, CostState.UNAVAILABLE.value):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{field_name}.state must be 'measured' or 'unavailable'")
        state = CostState(state_raw)
        unit = "usd_micros"
        if has_canonical:
            unit_raw = raw.get("unit")
            if not isinstance(unit_raw, str) or not unit_raw.strip():
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{field_name}.unit must be a non-empty string")
            unit = unit_raw.strip()
            amount_val = raw.get("amount")
            amount_key = "amount"
        else:
            amount_val = raw.get("usd_micros")
            amount_key = "usd_micros"
        reason = raw.get("unavailable_reason")
        if state is CostState.MEASURED:
            if type(amount_val) is not int or amount_val < 0:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{field_name}.{amount_key} must be a non-negative int")
            if reason is not None:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{field_name}.unavailable_reason must be null when measured")
            return cls(state=state, usd_micros=amount_val, unavailable_reason=None, unit=unit)
        if amount_val is not None:
            raise McpRefusal(
                Code.TRANSPORT_FAILED,
                Stage.RESULT,
                f"missing_measurement_coercion: {field_name}.{amount_key} must be null when unavailable (never coerced to 0)",
            )
        if not isinstance(reason, str) or not reason.strip():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{field_name}.unavailable_reason is required when unavailable")
        return cls(state=state, usd_micros=None, unavailable_reason=reason.strip(), unit=unit)

    def to_wire(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "usd_micros": self.usd_micros,
            "unavailable_reason": self.unavailable_reason,
        }

    def to_canonical_wire(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "unit": self.unit,
            "amount": self.usd_micros,
            "unavailable_reason": self.unavailable_reason,
        }


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def _sha256_prefixed(value: object) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json(value)).hexdigest()


def _require_non_empty_str(mapping: Mapping[str, Any], key: str, *, stage: Stage) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise McpRefusal(Code.TRANSPORT_FAILED, stage, f"missing or invalid string field {key!r}")
    return val.strip()


def _validate_http_url(raw: str, *, stage: Stage) -> str:
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise McpRefusal(Code.ARGUMENTS_INVALID, stage, "invalid MCP endpoint URL")
    parsed = urlsplit(raw)
    if parsed.username is not None or parsed.password is not None:
        raise McpRefusal(Code.ARGUMENTS_INVALID, stage, "MCP URL must not embed credentials")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return raw
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return raw
    raise McpRefusal(Code.ARGUMENTS_INVALID, stage, "MCP URL must use https or loopback http")


def server_card_url(server_url: str) -> str:
    """Derive the canonical SEP-2127 `/.well-known/mcp/server-card.json` URL for an HTTP MCP server."""
    checked = _validate_http_url(server_url, stage=Stage.CATALOG)
    parsed = urlsplit(checked)
    return urlunsplit((parsed.scheme, parsed.netloc, SERVER_CARD_WELL_KNOWN_PATH, "", ""))


def _parse_cache_scope(raw: object, *, stage: Stage) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return CACHE_SCOPE_PRIVATE
    directives = {part.strip().lower().split("=", 1)[0] for part in raw.split(",") if part.strip()}
    if "public" in directives and "private" not in directives and "no-store" not in directives:
        return CACHE_SCOPE_PUBLIC
    if "private" in directives or "no-store" in directives:
        return CACHE_SCOPE_PRIVATE
    raise McpRefusal(Code.TRANSPORT_FAILED, stage, f"unrecognized Cache-Control scope {raw!r}")


@dataclass(frozen=True, slots=True)
class ServerCard:
    """Validated SEP-2127 pre-connection MCP Server Card."""

    protocol_version: str
    server_name: str
    server_version: str
    mcp_endpoint: str
    cache_scope: str
    auth_methods: tuple[str, ...]
    supports_cimd: bool
    supports_tasks: bool
    supports_mrtr: bool
    supports_events: bool
    supports_apps: bool
    supports_skills: bool
    tools_digest: str | None
    extensions: tuple[str, ...]
    ontology: dict[str, Any] | None = None
    openresearch: dict[str, Any] | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "protocolVersion": self.protocol_version,
            "serverInfo": {"name": self.server_name, "version": self.server_version},
            "endpoints": {"mcp": self.mcp_endpoint},
            "cacheControl": self.cache_scope,
            "auth": {"methods": list(self.auth_methods), "cimdSupported": self.supports_cimd},
            "capabilities": {
                "tasks": self.supports_tasks,
                "mrtr": self.supports_mrtr,
                "events": self.supports_events,
                "apps": self.supports_apps,
                "skills": self.supports_skills,
            },
            "toolsDigest": self.tools_digest,
            "extensions": list(self.extensions),
        }
        if self.ontology is not None:
            out["ontology"] = dict(self.ontology)
        if self.openresearch is not None:
            out["openresearch"] = dict(self.openresearch)
        return out


def _cap_enabled(caps: Mapping[str, Any], ext_map: Mapping[str, Any], key: str, ext_uris: tuple[str, ...]) -> bool:
    val = caps.get(key)
    if val is True or (isinstance(val, Mapping) and val.get("supported", True) is not False):
        return True
    ext_val = ext_map.get(key)
    if isinstance(ext_val, Mapping) and ext_val.get("supported") is True:
        return True
    return any(uri in ext_map for uri in ext_uris)


def parse_server_card(raw: Mapping[str, Any]) -> ServerCard:
    """Parse and validate a `/.well-known/mcp/server-card.json` payload fail-closed."""
    if not isinstance(raw, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server card must be a JSON object")
    check_known_keys(raw, _SERVER_CARD_KEYS, label="server card")
    check_deprecations(raw, label="server card")
    version = extract_server_card_version(raw, SUPPORTED_PROTOCOL_VERSIONS)
    server_name, server_version = extract_server_card_info(raw)
    mcp_endpoint = _validate_http_url(extract_server_card_endpoint(raw), stage=Stage.CATALOG)
    caps = raw.get("capabilities") or {}
    if not isinstance(caps, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "capabilities must be an object")
    auth_methods, supports_cimd = extract_server_card_auth(raw)
    tools_digest = extract_tools_digest(raw)
    extract_knowledge_bundle_digest(raw)
    ontology = extract_server_card_ontology(raw)
    openresearch = extract_server_card_openresearch(raw)
    extensions = extract_extensions(raw, caps)
    ext_map: dict[str, Any] = {}
    for container in (raw.get("extensions"), caps.get("extensions")):
        if isinstance(container, Mapping):
            ext_map.update(container)
    cache_scope = extract_cache_scope(
        raw,
        header=None,
        default_scope=CACHE_SCOPE_PUBLIC,
        parse_fn=_parse_cache_scope,
        stage=Stage.CATALOG,
    )
    return ServerCard(
        protocol_version=version,
        server_name=server_name,
        server_version=server_version,
        mcp_endpoint=mcp_endpoint,
        cache_scope=cache_scope,
        auth_methods=auth_methods,
        supports_cimd=supports_cimd,
        supports_tasks=_cap_enabled(caps, ext_map, "tasks", ("io.modelcontextprotocol/tasks",)),
        supports_mrtr=_cap_enabled(caps, ext_map, "mrtr", ("io.modelcontextprotocol/mrtr",)),
        supports_events=_cap_enabled(caps, ext_map, "events", ("io.modelcontextprotocol/events",)),
        supports_apps=_cap_enabled(caps, ext_map, "apps", ("io.modelcontextprotocol/apps",)),
        supports_skills=_cap_enabled(caps, ext_map, "skills", ("io.modelcontextprotocol/skills",)),
        tools_digest=tools_digest,
        extensions=extensions,
        ontology=ontology,
        openresearch=openresearch,
    )


async def fetch_server_card(
    server_url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_seconds: float = 10.0,
) -> ServerCard:
    """Fetch and parse a server's `/.well-known/mcp/server-card.json` document."""
    url = server_card_url(server_url)
    try:
        async with httpx.AsyncClient(transport=transport, timeout=timeout_seconds, follow_redirects=False, trust_env=False) as client:
            response = await client.get(url, headers={"Accept": "application/json"})
    except httpx.TimeoutException as exc:
        raise McpRefusal(Code.TIMEOUT, Stage.CATALOG, f"server card request timed out for {url}") from exc
    except httpx.HTTPError as exc:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"server card fetch failed: {exc}") from exc
    if response.status_code != 200:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"server card returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server card response is not valid JSON") from exc
    if isinstance(payload, dict) and "cacheControl" not in payload and "cache-control" in response.headers:
        payload = {**payload, "cacheControl": response.headers["cache-control"]}
    return parse_server_card(payload)


@dataclass(frozen=True, slots=True)
class DiscoverResult:
    """Normalized `server/discover` response with deterministic tool order & host-vetted classes."""

    server_id: str
    identity: str
    protocol_version: str
    instructions: str
    cache_scope: str
    digest: str
    tools: tuple[dict[str, Any], ...]
    capabilities: dict[str, Any]
    extensions: tuple[str, ...]


def negotiate_discover(
    server: ServerDef,
    payload: Mapping[str, Any],
    *,
    cache_control_header: str | None = None,
) -> DiscoverResult:
    """Validate `server/discover`, sort tools deterministically, and classify under host policy."""
    if not isinstance(payload, Mapping):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server/discover result must be a JSON object")
    check_known_keys(payload, _DISCOVER_KEYS, label="server/discover")
    check_deprecations(payload, label="server/discover")
    extract_knowledge_bundle_digest(payload)
    version = extract_discover_version(payload, SUPPORTED_PROTOCOL_VERSIONS, MCP_PROTOCOL_VERSION_20260728)
    from ..limits import LIMITS
    from .catalog import canonical, check_tool

    raw_tools = payload.get("tools", [])
    if not isinstance(raw_tools, list):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "server/discover tools must be a list")
    if len(raw_tools) > LIMITS.mcp_catalog_tools_max:
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "server/discover exceeds tool limit")
    host_policy = policy_for(server)
    normalized: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for raw in raw_tools:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("name"), str) or not raw["name"].strip():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, "each discovered tool must have a non-empty name")
        check_tool(dict(raw))
        name = raw["name"]
        if name in seen_names:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"duplicate tool name {name!r} in server/discover")
        seen_names.add(name)
        annotations = raw.get("annotations") if isinstance(raw.get("annotations"), Mapping) else {}
        entry: dict[str, Any] = {
            "name": name,
            "description": str(raw.get("description") or ""),
            "input_schema": dict(raw.get("inputSchema") or {"type": "object"}),
            "annotations": dict(annotations),
            # Advisory annotations NEVER override host policy classification!
            "class": str(classify(host_policy, name, dict(annotations))),
        }
        if raw.get("outputSchema") is not None:
            entry["output_schema"] = raw["outputSchema"]
        normalized.append(entry)
    normalized.sort(key=lambda item: item["name"])
    instructions = str(payload.get("instructions") or "")
    if len(canonical(instructions)) > LIMITS.mcp_schema_bytes_max:
        raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.CATALOG, "server/discover instructions exceed byte limit")
    caps = dict(payload.get("capabilities") or {}) if isinstance(payload.get("capabilities"), Mapping) else {}
    for deprecated in _DEPRECATED_CAPABILITIES:
        caps.pop(deprecated, None)
    extensions = extract_extensions(payload, caps)
    cache_scope = extract_cache_scope(
        payload,
        header=cache_control_header,
        default_scope=CACHE_SCOPE_PRIVATE,
        parse_fn=_parse_cache_scope,
        stage=Stage.CATALOG,
    )
    digest = _sha256_prefixed({"identity": server.identity, "instructions": instructions, "tools": normalized})
    advertised = payload.get("toolsDigest")
    if advertised is not None and advertised != digest:
        raise McpRefusal(Code.CATALOG_DRIFT, Stage.CATALOG, "server/discover toolsDigest does not match canonical tools")
    return DiscoverResult(
        server_id=server.id,
        identity=server.identity,
        protocol_version=version,
        instructions=instructions,
        cache_scope=cache_scope,
        digest=digest,
        tools=tuple(normalized),
        capabilities=caps,
        extensions=extensions,
    )


class DeterministicToolCache:
    """In-memory deterministic tool cache separating `public` vs `private` scopes and account labels."""

    def __init__(self, *, max_entries: int = 128) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        self._max_entries = max_entries
        self._entries: dict[tuple[str, str, str | None], DiscoverResult] = {}

    def put(self, result: DiscoverResult, *, account_label: str | None = None) -> None:
        if result.cache_scope not in _CACHE_SCOPES:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.CATALOG, f"invalid cache scope {result.cache_scope!r}")
        effective_account = None if result.cache_scope == CACHE_SCOPE_PUBLIC else account_label
        key = (result.identity, result.cache_scope, effective_account)
        if key not in self._entries and len(self._entries) >= self._max_entries:
            oldest = next(iter(self._entries))
            del self._entries[oldest]
        self._entries[key] = result

    def get(
        self,
        identity: str,
        *,
        cache_scope: str = CACHE_SCOPE_PRIVATE,
        account_label: str | None = None,
    ) -> DiscoverResult | None:
        if cache_scope not in _CACHE_SCOPES:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.CATALOG, f"invalid cache scope {cache_scope!r}")
        effective_account = None if cache_scope == CACHE_SCOPE_PUBLIC else account_label
        return self._entries.get((identity, cache_scope, effective_account))

    def invalidate(self, identity: str, *, account_label: str | None = None) -> int:
        removed = 0
        for key in list(self._entries):
            if key[0] == identity and (account_label is None or key[2] == account_label):
                del self._entries[key]
                removed += 1
        return removed


# ---------------------------------------------------------------------------
# Redesigned MCP Tasks (`tasks/get`, `tasks/update`, `tasks/cancel`)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    task_id: str
    execution_status: str
    cleanup_status: str
    attempt: int
    generation: int
    in_doubt: bool
    cost: CostMeasurement
    retained_until_utc: str | None = None
    reconciliation_owner: str | None = None
    object_ref: dict[str, Any] | None = None
    result_payload: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class TaskUpdateReceipt:
    task_id: str
    accepted: bool
    attempt: int
    generation: int
    execution_status: str
    in_doubt: bool = False
    reconciliation_owner: str | None = None


@dataclass(frozen=True, slots=True)
class TaskCancelReceipt:
    task_id: str
    termination_intent_recorded: bool
    execution_status: str
    cleanup_status: str
    attempt: int
    generation: int
    in_doubt: bool = False
    reconciliation_owner: str | None = None


def _require_pos_int(raw: object, name: str) -> int:
    if type(raw) is not int or raw < 1:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"{name} must be a positive integer")
    return raw


def _validate_retention(retained_until_utc: str | None, *, now: datetime | None = None) -> None:
    if retained_until_utc is None:
        return
    try:
        # Preserve wire parsing: fromisoformat alone also accepts Z as a date/time separator.
        normalized = retained_until_utc.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "retained_until_utc must be RFC3339 UTC") from exc
    if parsed.tzinfo is None:
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "retained_until_utc must include timezone")
    baseline = now or datetime.now(UTC)
    if parsed < baseline + timedelta(hours=1):
        raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "terminal task receipt retention below 1h minimum")


class McpTasksClient:
    """Client for 2026-07-28 MCP Tasks (`tasks/get`, `tasks/update`, `tasks/cancel`).

    Explicitly rejects legacy `tasks/result` and preserves `(attempt, generation)` fencing,
    separate `execution_status`/`cleanup_status`, and `in_doubt` semantics on timeout.
    """

    def __init__(
        self,
        server: ServerDef,
        rpc_call: Callable[[str, dict[str, Any]], Mapping[str, Any]],
        *,
        reconciliation_owner: str = "synth-code.mcp_host.tasks",
    ) -> None:
        self.server = server
        self._rpc = rpc_call
        self.reconciliation_owner = reconciliation_owner

    def call_raw(self, method: str, params: dict[str, Any]) -> Mapping[str, Any]:
        if method == "tasks/result":
            raise McpRefusal(
                Code.TRANSPORT_FAILED,
                Stage.REQUEST,
                "legacy 'tasks/result' is removed in MCP 2026-07-28; use 'tasks/get' and 'tasks/update'",
                retryable=False,
            )
        return self._rpc(method, params)

    def get_task(
        self,
        task_id: str,
        *,
        expected_attempt: int | None = None,
        expected_generation: int | None = None,
        now: datetime | None = None,
    ) -> TaskSnapshot:
        if not isinstance(task_id, str) or not _SAFE_SLUG_RE.fullmatch(task_id):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"invalid task_id {task_id!r}")
        params: dict[str, Any] = {"taskId": task_id}
        if expected_attempt is not None:
            params["attempt"] = _require_pos_int(expected_attempt, "expected_attempt")
        if expected_generation is not None:
            params["generation"] = _require_pos_int(expected_generation, "expected_generation")
        try:
            raw = self.call_raw("tasks/get", params)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise McpRefusal(
                Code.TIMEOUT,
                Stage.CALL,
                f"upstream_timeout:{self.server.id}:tasks/get (owner={self.reconciliation_owner})",
                retryable=True,
            ) from exc
        if not isinstance(raw, Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "tasks/get reply must be an object")
        exec_status = _require_non_empty_str(raw, "execution_status", stage=Stage.RESULT)
        if exec_status not in _EXECUTION_STATUSES:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"unknown execution_status {exec_status!r}")
        cleanup_status = _require_non_empty_str(raw, "cleanup_status", stage=Stage.RESULT)
        if cleanup_status not in _CLEANUP_STATUSES:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"unknown cleanup_status {cleanup_status!r}")
        attempt = _require_pos_int(raw.get("attempt"), "attempt")
        generation = _require_pos_int(raw.get("generation"), "generation")
        if expected_attempt is not None and attempt != expected_attempt:
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.RESULT, f"attempt fence mismatch: {attempt} != {expected_attempt}")
        if expected_generation is not None and generation != expected_generation:
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.RESULT, f"generation fence mismatch: {generation} != {expected_generation}")
        in_doubt = raw.get("in_doubt", False)
        if type(in_doubt) is not bool:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "in_doubt must be a boolean")
        cost = CostMeasurement.from_wire(raw.get("cost"), field_name="cost")
        retained_until = raw.get("retained_until_utc")
        if exec_status in {"succeeded", "failed", "cancelled"} and retained_until is not None:
            if not isinstance(retained_until, str):
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "retained_until_utc must be a string")
            _validate_retention(retained_until, now=now)
        return TaskSnapshot(
            task_id=task_id,
            execution_status=exec_status,
            cleanup_status=cleanup_status,
            attempt=attempt,
            generation=generation,
            in_doubt=in_doubt,
            cost=cost,
            retained_until_utc=retained_until,
            reconciliation_owner=raw.get("reconciliation_owner"),
            object_ref=dict(raw["object_ref"]) if isinstance(raw.get("object_ref"), Mapping) else None,
            result_payload=dict(raw["result"]) if isinstance(raw.get("result"), Mapping) else None,
        )

    def update_task(
        self,
        task_id: str,
        *,
        attempt: int,
        generation: int,
        update: Mapping[str, Any],
        idempotency_key: str,
    ) -> TaskUpdateReceipt:
        if not isinstance(task_id, str) or not _SAFE_SLUG_RE.fullmatch(task_id):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"invalid task_id {task_id!r}")
        if not isinstance(idempotency_key, str) or not (1 <= len(idempotency_key) <= 160):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "idempotency_key must be 1..160 chars")
        params = {
            "taskId": task_id,
            "attempt": _require_pos_int(attempt, "attempt"),
            "generation": _require_pos_int(generation, "generation"),
            "idempotencyKey": idempotency_key,
            "update": dict(update),
        }
        try:
            raw = self.call_raw("tasks/update", params)
        except (TimeoutError, httpx.TimeoutException):
            return TaskUpdateReceipt(
                task_id=task_id,
                accepted=False,
                attempt=attempt,
                generation=generation,
                execution_status="in_doubt",
                in_doubt=True,
                reconciliation_owner=f"upstream_timeout:{self.server.id}:tasks/update:{self.reconciliation_owner}",
            )
        exec_status = _require_non_empty_str(raw, "execution_status", stage=Stage.RESULT)
        if exec_status not in _EXECUTION_STATUSES:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"unknown execution_status {exec_status!r}")
        return TaskUpdateReceipt(
            task_id=task_id,
            accepted=bool(raw.get("accepted", False)),
            attempt=_require_pos_int(raw.get("attempt", attempt), "attempt"),
            generation=_require_pos_int(raw.get("generation", generation), "generation"),
            execution_status=exec_status,
            in_doubt=bool(raw.get("in_doubt", False)),
            reconciliation_owner=raw.get("reconciliation_owner"),
        )

    def cancel_task(
        self,
        task_id: str,
        *,
        attempt: int,
        generation: int,
        idempotency_key: str,
        reason: str,
    ) -> TaskCancelReceipt:
        if not isinstance(task_id, str) or not _SAFE_SLUG_RE.fullmatch(task_id):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, f"invalid task_id {task_id!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.REQUEST, "cancel reason must be non-empty")
        params = {
            "taskId": task_id,
            "attempt": _require_pos_int(attempt, "attempt"),
            "generation": _require_pos_int(generation, "generation"),
            "idempotencyKey": idempotency_key,
            "reason": reason.strip(),
        }
        try:
            raw = self.call_raw("tasks/cancel", params)
        except (TimeoutError, httpx.TimeoutException):
            return TaskCancelReceipt(
                task_id=task_id,
                termination_intent_recorded=True,
                execution_status="in_doubt",
                cleanup_status="in_doubt",
                attempt=attempt,
                generation=generation,
                in_doubt=True,
                reconciliation_owner=f"upstream_timeout:{self.server.id}:tasks/cancel:{self.reconciliation_owner}",
            )
        exec_status = _require_non_empty_str(raw, "execution_status", stage=Stage.RESULT)
        cleanup_status = _require_non_empty_str(raw, "cleanup_status", stage=Stage.RESULT)
        if exec_status not in _EXECUTION_STATUSES or cleanup_status not in _CLEANUP_STATUSES:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "invalid status in tasks/cancel receipt")
        return TaskCancelReceipt(
            task_id=task_id,
            termination_intent_recorded=bool(raw.get("termination_intent_recorded", False)),
            execution_status=exec_status,
            cleanup_status=cleanup_status,
            attempt=_require_pos_int(raw.get("attempt", attempt), "attempt"),
            generation=_require_pos_int(raw.get("generation", generation), "generation"),
            in_doubt=bool(raw.get("in_doubt", False)),
            reconciliation_owner=raw.get("reconciliation_owner"),
        )
