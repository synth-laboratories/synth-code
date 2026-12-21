"""Unified redacted ``/keys`` readiness snapshot and ``/experimental`` local catalog.

Implements two strictly observational, secret-redacted diagnostic surfaces:

1. **Redacted ``/keys`` Readiness Snapshot (``ReadinessSnapshot``, ``ReadinessCache``)**:
   Separates account routing, advisor funding, customer-key optimizer launch readiness,
   external host binding (Codex), local on-device speech, Rex terminal integration, and
   plugin data-authority status without ever launching a job, minting a session, or
   sending a metered inference request. All accidental secret-shaped values are scrubbed
   before storage or rendering, and cached snapshots invalidate immediately whenever any
   dimension of the cache key changes or on explicit logout/revoke/reattach events.

2. **``/experimental`` Local Experiment Catalog (``ExperimentalCatalog``)**:
   Keeps ``gepa-ai`` in the standard ``/plugins`` catalog and exposes only the two
   supported local-only experiments (``hillclimb-gepa`` and ``local-index``) under
   ``/experimental`` — never cloud swarms, hosted Index, or unsupported alpha features.
   Each experiment reports a typed state (``disabled``, ``missing``, ``incompatible``,
   or ``enabled``) with an exact ``why`` explanation and safe ``next_action``.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from .redact import redact as _base_redact

__all__ = [
    "EXPERIMENTAL_CATALOG_SCHEMA",
    "LOCAL_SPEECH_PROVIDER_CHARGE",
    "READINESS_SNAPSHOT_SCHEMA",
    "STANDARD_PLUGIN_IDS",
    "SUPPORTED_EXPERIMENT_IDS",
    "AccountRouteReadiness",
    "AdvisorFundingReadiness",
    "AdvisorFundingStatus",
    "CacheInvalidationRecord",
    "ExperimentEntry",
    "ExperimentPrerequisite",
    "ExperimentState",
    "ExperimentalCatalog",
    "ExternalHostReadiness",
    "ExternalHostStatus",
    "HillclimbGepaProbe",
    "InvalidationReason",
    "LocalIndexProbe",
    "LocalSpeechReadiness",
    "LocalSpeechRoute",
    "MicrophonePermission",
    "OptimizerLaunchReadiness",
    "OptimizerLaunchStatus",
    "PluginReadiness",
    "PluginStatus",
    "ReadinessCache",
    "ReadinessCacheKey",
    "ReadinessSnapshot",
    "ReadinessValidationError",
    "RexIntegrationReadiness",
    "RexIntegrationStatus",
    "SecretRedactionError",
    "StandardPluginEntry",
    "UnsupportedExperimentError",
    "build_account_route_readiness",
    "build_advisor_funding_readiness",
    "build_experimental_catalog",
    "build_external_host_readiness",
    "build_local_speech_readiness",
    "build_optimizer_launch_readiness",
    "build_rex_integration_readiness",
    "contains_secret",
    "fingerprint_secret",
    "observe_readiness_snapshot",
    "render_experimental_text",
    "render_readiness_text",
    "scrub_mapping",
    "scrub_secret_text",
    "validate_experiment_id",
]

READINESS_SNAPSHOT_SCHEMA = "synth.readiness-snapshot.v1"
EXPERIMENTAL_CATALOG_SCHEMA = "synth.experimental-catalog.v1"
LOCAL_SPEECH_PROVIDER_CHARGE: Literal["none_local_only"] = "none_local_only"

STANDARD_PLUGIN_IDS: tuple[str, ...] = ("gepa-ai",)
SUPPORTED_EXPERIMENT_IDS: tuple[str, ...] = ("hillclimb-gepa", "local-index")
_SUPPORTED_EXPERIMENT_SET: frozenset[str] = frozenset(SUPPORTED_EXPERIMENT_IDS)

_micro_usd_scale = Decimal(1_000_000)
_redacted_marker = "[REDACTED]"


class ReadinessValidationError(ValueError):
    """Raised when a readiness record violates a structural or safety invariant."""

    code = "readiness_validation_error"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        self.detail = detail
        super().__init__(f"{self.code}: {detail}")


class SecretRedactionError(ReadinessValidationError):
    """Raised when strict secret rejection mode detects a raw credential."""

    code = "secret_value_rejected"


class UnsupportedExperimentError(ReadinessValidationError):
    """Raised when an unsupported or non-local experiment is requested."""

    code = "unsupported_experiment"


class AdvisorFundingStatus(StrEnum):
    """Typed observational readiness status for advisor funding."""

    READY = "ready"
    EXHAUSTED = "exhausted"
    REVOKED = "revoked"
    UNAUTHENTICATED = "unauthenticated"
    UNAVAILABLE = "unavailable"


class OptimizerLaunchStatus(StrEnum):
    """Typed readiness status for local customer-key optimizer launches."""

    READY = "ready"
    MISSING_CUSTOMER_KEY = "missing_customer_key"
    DOCKER_UNAVAILABLE = "docker_unavailable"
    CONSENT_REQUIRED = "consent_required"
    UNAVAILABLE = "unavailable"


class ExternalHostStatus(StrEnum):
    """Typed readiness status for an external host binding (such as Codex)."""

    READY = "ready"
    UNREGISTERED = "unregistered"
    REVOKED = "revoked"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


class LocalSpeechRoute(StrEnum):
    """Local-only speech recognition route; network fallback is permanently disabled."""

    ON_DEVICE_ONLY = "on_device_only"
    UNAVAILABLE = "unavailable"


class MicrophonePermission(StrEnum):
    """OS microphone permission state for on-device speech input."""

    GRANTED = "granted"
    DENIED = "denied"
    NOT_DETERMINED = "not_determined"
    UNSUPPORTED = "unsupported"


class RexIntegrationStatus(StrEnum):
    """Readiness status for optional Rex terminal integration."""

    READY = "ready"
    PARTIAL = "partial"
    NOT_INSTALLED = "not_installed"
    UNAVAILABLE = "unavailable"


class PluginStatus(StrEnum):
    """Readiness state for a single plugin or local experiment entry."""

    READY = "ready"
    DISABLED = "disabled"
    MISSING = "missing"
    INCOMPATIBLE = "incompatible"
    UNAVAILABLE = "unavailable"


class ExperimentState(StrEnum):
    """Closed state set for entries in ``/experimental``."""

    DISABLED = "disabled"
    MISSING = "missing"
    INCOMPATIBLE = "incompatible"
    ENABLED = "enabled"


class InvalidationReason(StrEnum):
    """Explicit cache invalidation reasons for ``ReadinessCache``."""

    LOGOUT = "logout"
    REVOKE = "revoke"
    REATTACH = "reattach"
    KEY_CHANGED = "key_changed"
    ACCOUNT_CHANGED = "account_changed"
    ORG_CHANGED = "org_changed"
    ROUTE_CHANGED = "route_changed"
    WORKSPACE_CHANGED = "workspace_changed"
    POLICY_CHANGED = "policy_changed"
    BINDING_GENERATION_CHANGED = "binding_generation_changed"
    MANUAL = "manual"


_FIELD_INVALIDATION_REASONS: dict[str, InvalidationReason] = {
    "key_fingerprint": InvalidationReason.KEY_CHANGED,
    "account_id": InvalidationReason.ACCOUNT_CHANGED,
    "org_id": InvalidationReason.ORG_CHANGED,
    "route": InvalidationReason.ROUTE_CHANGED,
    "workspace_id": InvalidationReason.WORKSPACE_CHANGED,
    "policy_digest": InvalidationReason.POLICY_CHANGED,
    "binding_generation": InvalidationReason.BINDING_GENERATION_CHANGED,
}

# Ordered from most specific structural secret formats to general assignment patterns.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.DOTALL),
    re.compile(r"(?i)(https?://)([^/\s:@]+):([^/\s@]+)@"),
    re.compile(r"(?i)\b" + "x-" + "access-token" + r"(?:[:=\s]+[^\s'\"@,;}\]]+)?"),
    re.compile(r"(?i)\bauthorization\s*[:=]\s*(?:bearer|basic|token)\s+[^\s'\",;}\]]+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{8,}"),
    re.compile(r"\b(?:sk|pk|rk)-(?:proj-|ant-|live-|test-|svcacct-)?[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bsyn(?:th)?_(?:sk|ak|tok|key|live|test)_[A-Za-z0-9_-]{6,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat|glpat)_[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{8,}\b"),
    re.compile(r"\bya29\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"),
    re.compile(
        r"(?i)\b[A-Z0-9_]*(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token"
        r"|oauth[_-]?token|client[_-]?secret|secret[_-]?key|private[_-]?key|password|passwd"
        r"|secret|token)[A-Z0-9_]*\s*[:=]\s*(?!\[REDACTED\])['\"]?[^\s'\"\]},;]{4,}['\"]?"
    ),
)

_URL_CREDS_PATTERN = _SECRET_PATTERNS[1]
_BASE_REDACTED_TAG = re.compile(r"\[REDACTED:[a-z_]+\]")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def contains_secret(text: str) -> bool:
    """Return True when ``text`` contains any recognized secret or credential shape."""
    if not text:
        return False
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text) is not None:
            return True
    _, found = _base_redact(text)
    return bool(found)


def scrub_secret_text(text: str, *, reject: bool = False) -> str:
    """Scrub all secret-shaped tokens from ``text``, or raise when ``reject=True``."""
    if type(text) is not str:
        raise ReadinessValidationError("expected a string value for redaction")
    if reject and contains_secret(text):
        raise SecretRedactionError("raw credential or secret token is not permitted in readiness output")
    cleaned = text
    for pattern in _SECRET_PATTERNS:
        if pattern is _URL_CREDS_PATTERN:
            cleaned = pattern.sub(rf"\g<1>{_redacted_marker}@", cleaned)
        else:
            cleaned = pattern.sub(_redacted_marker, cleaned)
    cleaned, _ = _base_redact(cleaned)
    cleaned = _BASE_REDACTED_TAG.sub(_redacted_marker, cleaned)
    return cleaned


def _scrub_optional_text(value: str | None, name: str, *, reject: bool = False) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise ReadinessValidationError(f"{name} must be a string or None")
    cleaned = scrub_secret_text(value, reject=reject).strip()
    return cleaned if cleaned else None


def _scrub_required_text(value: str, name: str, *, reject: bool = False) -> str:
    if type(value) is not str or not value.strip():
        raise ReadinessValidationError(f"{name} must be a non-empty string")
    cleaned = scrub_secret_text(value, reject=reject).strip()
    if not cleaned:
        raise ReadinessValidationError(f"{name} must be a non-empty string")
    return cleaned


def fingerprint_secret(raw_secret: str) -> str:
    """Derive a non-reversible SHA-256 fingerprint for cache keying without storing raw secret bytes."""
    if type(raw_secret) is not str or not raw_secret.strip():
        raise ReadinessValidationError("raw_secret must be a non-empty string")
    digest = hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _scrub_cache_token(value: str, name: str, *, hash_if_secret: bool = False) -> str:
    if type(value) is not str:
        raise ReadinessValidationError(f"{name} must be a string")
    stripped = value.strip()
    if not stripped:
        return ""
    if contains_secret(stripped):
        if hash_if_secret:
            return fingerprint_secret(stripped)
        return scrub_secret_text(stripped)
    return stripped


def scrub_mapping(value: Any) -> Any:
    """Recursively scrub any secret-shaped string inside a JSON-serializable structure."""
    if isinstance(value, str):
        return scrub_secret_text(value)
    if isinstance(value, Mapping):
        return {scrub_secret_text(str(k)): scrub_mapping(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_mapping(item) for item in value]
    if isinstance(value, tuple):
        return [scrub_mapping(item) for item in value]
    return value


def _require_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ReadinessValidationError(f"{name} must be a bool")
    return value


def _require_non_negative_int(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ReadinessValidationError(f"{name} must be a non-negative integer")
    return value


def _require_optional_non_negative_int(value: object, name: str) -> int | None:
    if value is None:
        return None
    return _require_non_negative_int(value, name)


def _format_usd_from_micro_units(amount_micro_units: int | None) -> str:
    if amount_micro_units is None:
        return "unknown"
    dollars = (Decimal(amount_micro_units) / _micro_usd_scale).quantize(Decimal("0.01"))
    return f"${dollars:,}"


def validate_experiment_id(experiment_id: str) -> str:
    """Validate that ``experiment_id`` is one of the two supported local experiments."""
    if type(experiment_id) is not str or not experiment_id.strip():
        raise UnsupportedExperimentError("experiment_id must be a non-empty string")
    normalized = scrub_secret_text(experiment_id).strip()
    if normalized not in _SUPPORTED_EXPERIMENT_SET:
        supported = ", ".join(SUPPORTED_EXPERIMENT_IDS)
        raise UnsupportedExperimentError(
            f"experiment {normalized!r} is not supported; local experiments are restricted to: {supported}"
        )
    return normalized


# ---------------------------------------------------------------------------
# Readiness Dimensions (SUB-248)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccountRouteReadiness:
    """Dimension 1: Configured account/key route and verified principal summary."""

    configured_route: str
    credential_present: bool
    verified_principal: str | None
    plan: str | None
    allowance_remaining_micros: int | None
    stale_or_unavailable: bool = False
    reset_at: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "configured_route", _scrub_required_text(self.configured_route, "configured_route"))
        _require_bool(self.credential_present, "credential_present")
        object.__setattr__(
            self, "verified_principal", _scrub_optional_text(self.verified_principal, "verified_principal")
        )
        object.__setattr__(self, "plan", _scrub_optional_text(self.plan, "plan"))
        _require_optional_non_negative_int(self.allowance_remaining_micros, "allowance_remaining_micros")
        _require_bool(self.stale_or_unavailable, "stale_or_unavailable")
        object.__setattr__(self, "reset_at", _scrub_optional_text(self.reset_at, "reset_at"))
        object.__setattr__(self, "reason", _scrub_optional_text(self.reason, "reason"))

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "configured_route": self.configured_route,
            "credential_present": self.credential_present,
            "verified_principal": self.verified_principal,
            "plan": self.plan,
            "allowance_remaining_micros": self.allowance_remaining_micros,
            "stale_or_unavailable": self.stale_or_unavailable,
        }
        if self.reset_at is not None:
            payload["reset_at"] = self.reset_at
        if self.reason is not None:
            payload["reason"] = self.reason
        return scrub_mapping(payload)


@dataclass(frozen=True, slots=True)
class AdvisorFundingReadiness:
    """Dimension 2: Advisor funding grant, served model, and remaining cap status."""

    effective_grant: str | None
    served_model: str | None
    remaining_cap_micros: int | None
    status: AdvisorFundingStatus
    next_action: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "effective_grant", _scrub_optional_text(self.effective_grant, "effective_grant"))
        object.__setattr__(self, "served_model", _scrub_optional_text(self.served_model, "served_model"))
        _require_optional_non_negative_int(self.remaining_cap_micros, "remaining_cap_micros")
        if not isinstance(self.status, AdvisorFundingStatus):
            try:
                object.__setattr__(self, "status", AdvisorFundingStatus(self.status))
            except ValueError as exc:
                raise ReadinessValidationError(f"invalid advisor_funding status: {self.status!r}") from exc
        object.__setattr__(self, "next_action", _scrub_optional_text(self.next_action, "next_action"))
        object.__setattr__(self, "reason", _scrub_optional_text(self.reason, "reason"))
        if self.status is AdvisorFundingStatus.READY and self.remaining_cap_micros == 0:
            raise ReadinessValidationError("advisor_funding cannot be ready when remaining_cap_micros is 0")

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "effective_grant": self.effective_grant,
            "served_model": self.served_model,
            "remaining_cap_micros": self.remaining_cap_micros,
            "status": self.status.value,
            "next_action": self.next_action,
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        return scrub_mapping(payload)


@dataclass(frozen=True, slots=True)
class OptimizerLaunchReadiness:
    """Dimension 3: Customer-key Hillclimb optimizer launch readiness (separate from Free review)."""

    customer_api_key_present: bool
    docker_available: bool
    launch_consent_granted: bool
    status: OptimizerLaunchStatus
    next_action: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        _require_bool(self.customer_api_key_present, "customer_api_key_present")
        _require_bool(self.docker_available, "docker_available")
        _require_bool(self.launch_consent_granted, "launch_consent_granted")
        if not isinstance(self.status, OptimizerLaunchStatus):
            try:
                object.__setattr__(self, "status", OptimizerLaunchStatus(self.status))
            except ValueError as exc:
                raise ReadinessValidationError(f"invalid optimizer_launch status: {self.status!r}") from exc
        object.__setattr__(self, "next_action", _scrub_optional_text(self.next_action, "next_action"))
        object.__setattr__(self, "reason", _scrub_optional_text(self.reason, "reason"))
        if self.status is OptimizerLaunchStatus.READY:
            if not self.customer_api_key_present:
                raise ReadinessValidationError(
                    "optimizer_launch cannot be ready without a customer API key"
                )
            if not self.docker_available:
                raise ReadinessValidationError(
                    "optimizer_launch cannot be ready when Docker is unavailable"
                )
            if not self.launch_consent_granted:
                raise ReadinessValidationError(
                    "optimizer_launch cannot be ready without explicit launch consent"
                )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "customer_api_key_present": self.customer_api_key_present,
            "docker_available": self.docker_available,
            "launch_consent_granted": self.launch_consent_granted,
            "status": self.status.value,
            "next_action": self.next_action,
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        return scrub_mapping(payload)


@dataclass(frozen=True, slots=True)
class ExternalHostReadiness:
    """Dimension 4: External coding host registration and active binding state."""

    host_kind: str = "codex"
    registered: bool = False
    binding_active: bool = False
    generation: int = 0
    status: ExternalHostStatus = ExternalHostStatus.UNREGISTERED
    next_action: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "host_kind", _scrub_required_text(self.host_kind, "host_kind"))
        _require_bool(self.registered, "registered")
        _require_bool(self.binding_active, "binding_active")
        _require_non_negative_int(self.generation, "generation")
        if not isinstance(self.status, ExternalHostStatus):
            try:
                object.__setattr__(self, "status", ExternalHostStatus(self.status))
            except ValueError as exc:
                raise ReadinessValidationError(f"invalid external_host status: {self.status!r}") from exc
        object.__setattr__(self, "next_action", _scrub_optional_text(self.next_action, "next_action"))
        object.__setattr__(self, "reason", _scrub_optional_text(self.reason, "reason"))
        if self.status is ExternalHostStatus.READY and (
            not self.registered or not self.binding_active or self.generation == 0
        ):
            raise ReadinessValidationError(
                "external_host cannot be ready unless registered, binding_active, and generation > 0"
            )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "host_kind": self.host_kind,
            "registered": self.registered,
            "binding_active": self.binding_active,
            "generation": self.generation,
            "status": self.status.value,
            "next_action": self.next_action,
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        return scrub_mapping(payload)


@dataclass(frozen=True, slots=True)
class LocalSpeechReadiness:
    """Dimension 5: Strictly on-device speech readiness with guaranteed text fallback."""

    route: LocalSpeechRoute = LocalSpeechRoute.ON_DEVICE_ONLY
    microphone_permission: MicrophonePermission = MicrophonePermission.NOT_DETERMINED
    network_fallback_disabled: Literal[True] = True
    provider_charge: Literal["none_local_only"] = LOCAL_SPEECH_PROVIDER_CHARGE
    text_fallback_available: Literal[True] = True
    next_action: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.route, LocalSpeechRoute):
            try:
                object.__setattr__(self, "route", LocalSpeechRoute(self.route))
            except ValueError as exc:
                raise ReadinessValidationError(f"invalid local_speech route: {self.route!r}") from exc
        if not isinstance(self.microphone_permission, MicrophonePermission):
            try:
                object.__setattr__(
                    self, "microphone_permission", MicrophonePermission(self.microphone_permission)
                )
            except ValueError as exc:
                raise ReadinessValidationError(
                    f"invalid microphone_permission: {self.microphone_permission!r}"
                ) from exc
        if self.network_fallback_disabled is not True:
            raise ReadinessValidationError("local_speech.network_fallback_disabled must always be True")
        if self.provider_charge != LOCAL_SPEECH_PROVIDER_CHARGE:
            raise ReadinessValidationError(
                f"local_speech.provider_charge must always be {LOCAL_SPEECH_PROVIDER_CHARGE!r}"
            )
        if self.text_fallback_available is not True:
            raise ReadinessValidationError("local_speech.text_fallback_available must always be True")
        object.__setattr__(self, "next_action", _scrub_optional_text(self.next_action, "next_action"))
        object.__setattr__(self, "reason", _scrub_optional_text(self.reason, "reason"))

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "route": self.route.value,
            "microphone_permission": self.microphone_permission.value,
            "network_fallback_disabled": True,
            "provider_charge": LOCAL_SPEECH_PROVIDER_CHARGE,
            "text_fallback_available": True,
        }
        if self.next_action is not None:
            payload["next_action"] = self.next_action
        if self.reason is not None:
            payload["reason"] = self.reason
        return scrub_mapping(payload)


@dataclass(frozen=True, slots=True)
class RexIntegrationReadiness:
    """Dimension 6: Optional Rex terminal capability readiness."""

    installed: bool
    api_revision: str | None
    floating_layers_supported: bool
    idempotent_split_supported: bool
    status: RexIntegrationStatus
    next_action: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        _require_bool(self.installed, "installed")
        object.__setattr__(self, "api_revision", _scrub_optional_text(self.api_revision, "api_revision"))
        _require_bool(self.floating_layers_supported, "floating_layers_supported")
        _require_bool(self.idempotent_split_supported, "idempotent_split_supported")
        if not isinstance(self.status, RexIntegrationStatus):
            try:
                object.__setattr__(self, "status", RexIntegrationStatus(self.status))
            except ValueError as exc:
                raise ReadinessValidationError(f"invalid rex_integration status: {self.status!r}") from exc
        object.__setattr__(self, "next_action", _scrub_optional_text(self.next_action, "next_action"))
        object.__setattr__(self, "reason", _scrub_optional_text(self.reason, "reason"))

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "installed": self.installed,
            "api_revision": self.api_revision,
            "floating_layers_supported": self.floating_layers_supported,
            "idempotent_split_supported": self.idempotent_split_supported,
            "status": self.status.value,
        }
        if self.next_action is not None:
            payload["next_action"] = self.next_action
        if self.reason is not None:
            payload["reason"] = self.reason
        return scrub_mapping(payload)


@dataclass(frozen=True, slots=True)
class PluginReadiness:
    """Dimension 7 item: Per-plugin availability and data-authority summary."""

    name: str
    available: bool
    enabled: bool
    status: PluginStatus
    data_authority: str
    experimental: bool = False
    summary: str | None = None
    next_action: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _scrub_required_text(self.name, "name"))
        _require_bool(self.available, "available")
        _require_bool(self.enabled, "enabled")
        if not isinstance(self.status, PluginStatus):
            try:
                object.__setattr__(self, "status", PluginStatus(self.status))
            except ValueError as exc:
                raise ReadinessValidationError(f"invalid plugin status: {self.status!r}") from exc
        object.__setattr__(self, "data_authority", _scrub_required_text(self.data_authority, "data_authority"))
        _require_bool(self.experimental, "experimental")
        object.__setattr__(self, "summary", _scrub_optional_text(self.summary, "summary"))
        object.__setattr__(self, "next_action", _scrub_optional_text(self.next_action, "next_action"))

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "available": self.available,
            "enabled": self.enabled,
            "status": self.status.value,
            "data_authority": self.data_authority,
            "experimental": self.experimental,
        }
        if self.summary is not None:
            payload["summary"] = self.summary
        if self.next_action is not None:
            payload["next_action"] = self.next_action
        return scrub_mapping(payload)


# ---------------------------------------------------------------------------
# Cache Key & Explicit Invalidation Cache (SUB-248)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReadinessCacheKey:
    """Composite cache key that invalidates stale readiness on any state change."""

    key_fingerprint: str
    account_id: str
    org_id: str
    route: str
    workspace_id: str
    policy_digest: str
    binding_generation: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "key_fingerprint", _scrub_cache_token(self.key_fingerprint, "key_fingerprint", hash_if_secret=True)
        )
        object.__setattr__(
            self, "account_id", _scrub_cache_token(self.account_id, "account_id", hash_if_secret=True)
        )
        object.__setattr__(self, "org_id", _scrub_cache_token(self.org_id, "org_id", hash_if_secret=True))
        object.__setattr__(self, "route", _scrub_cache_token(self.route, "route"))
        object.__setattr__(self, "workspace_id", _scrub_cache_token(self.workspace_id, "workspace_id"))
        object.__setattr__(
            self, "policy_digest", _scrub_cache_token(self.policy_digest, "policy_digest", hash_if_secret=True)
        )
        _require_non_negative_int(self.binding_generation, "binding_generation")

    def as_tuple(self) -> tuple[str, str, str, str, str, str, int]:
        """Return the exact 7-element cache tuple."""
        return (
            self.key_fingerprint,
            self.account_id,
            self.org_id,
            self.route,
            self.workspace_id,
            self.policy_digest,
            self.binding_generation,
        )

    def diff_fields(self, other: ReadinessCacheKey) -> tuple[str, ...]:
        """Return the names of fields that differ between ``self`` and ``other``."""
        changed: list[str] = []
        for field_name in (
            "key_fingerprint",
            "account_id",
            "org_id",
            "route",
            "workspace_id",
            "policy_digest",
            "binding_generation",
        ):
            if getattr(self, field_name) != getattr(other, field_name):
                changed.append(field_name)
        return tuple(changed)

    def to_payload(self) -> dict[str, Any]:
        return scrub_mapping({
            "key_fingerprint": self.key_fingerprint,
            "account_id": self.account_id,
            "org_id": self.org_id,
            "route": self.route,
            "workspace_id": self.workspace_id,
            "policy_digest": self.policy_digest,
            "binding_generation": self.binding_generation,
        })


@dataclass(frozen=True, slots=True)
class CacheInvalidationRecord:
    """Audit record describing why a cached readiness snapshot was invalidated."""

    reason: str
    invalidated_at: str
    changed_fields: tuple[str, ...] = ()
    detail: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", _scrub_required_text(str(self.reason), "reason"))
        object.__setattr__(self, "invalidated_at", _scrub_required_text(self.invalidated_at, "invalidated_at"))
        object.__setattr__(self, "changed_fields", tuple(scrub_secret_text(f) for f in self.changed_fields))
        object.__setattr__(self, "detail", _scrub_optional_text(self.detail, "detail"))

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "reason": self.reason,
            "invalidated_at": self.invalidated_at,
            "changed_fields": list(self.changed_fields),
        }
        if self.detail is not None:
            payload["detail"] = self.detail
        return scrub_mapping(payload)


# ---------------------------------------------------------------------------
# Unified ReadinessSnapshot & Cache
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReadinessSnapshot:
    """Unified, strictly observational, secret-redacted ``/keys`` readiness record."""

    account_route: AccountRouteReadiness
    advisor_funding: AdvisorFundingReadiness
    optimizer_launch: OptimizerLaunchReadiness
    external_host: ExternalHostReadiness
    local_speech: LocalSpeechReadiness
    rex_integration: RexIntegrationReadiness
    plugins: tuple[PluginReadiness, ...] = ()
    captured_at: str = ""
    cache_key: ReadinessCacheKey | None = None
    observational_only: Literal[True] = True
    text_fallback_available: Literal[True] = True
    schema: str = READINESS_SNAPSHOT_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != READINESS_SNAPSHOT_SCHEMA:
            raise ReadinessValidationError(f"schema must be {READINESS_SNAPSHOT_SCHEMA!r}")
        if self.observational_only is not True:
            raise ReadinessValidationError("ReadinessSnapshot must always be observational_only=True")
        if self.text_fallback_available is not True:
            raise ReadinessValidationError("ReadinessSnapshot must always keep text_fallback_available=True")
        if not isinstance(self.account_route, AccountRouteReadiness):
            raise ReadinessValidationError("account_route must be an AccountRouteReadiness")
        if not isinstance(self.advisor_funding, AdvisorFundingReadiness):
            raise ReadinessValidationError("advisor_funding must be an AdvisorFundingReadiness")
        if not isinstance(self.optimizer_launch, OptimizerLaunchReadiness):
            raise ReadinessValidationError("optimizer_launch must be an OptimizerLaunchReadiness")
        if not isinstance(self.external_host, ExternalHostReadiness):
            raise ReadinessValidationError("external_host must be an ExternalHostReadiness")
        if not isinstance(self.local_speech, LocalSpeechReadiness):
            raise ReadinessValidationError("local_speech must be a LocalSpeechReadiness")
        if not isinstance(self.rex_integration, RexIntegrationReadiness):
            raise ReadinessValidationError("rex_integration must be a RexIntegrationReadiness")
        if self.cache_key is not None and not isinstance(self.cache_key, ReadinessCacheKey):
            raise ReadinessValidationError("cache_key must be a ReadinessCacheKey or None")
        plugins_tuple = tuple(self.plugins)
        for item in plugins_tuple:
            if not isinstance(item, PluginReadiness):
                raise ReadinessValidationError("every plugins entry must be a PluginReadiness")
        object.__setattr__(self, "plugins", plugins_tuple)
        captured = self.captured_at.strip() if isinstance(self.captured_at, str) else ""
        object.__setattr__(self, "captured_at", scrub_secret_text(captured) if captured else _utc_now())

    def to_payload(self) -> dict[str, Any]:
        """Return a deterministic, secret-scrubbed payload matching ``synth.readiness-snapshot.v1``."""
        payload: dict[str, Any] = {
            "schema": self.schema,
            "observational_only": True,
            "captured_at": self.captured_at,
            "text_fallback_available": True,
            "account_route": self.account_route.to_payload(),
            "advisor_funding": self.advisor_funding.to_payload(),
            "optimizer_launch": self.optimizer_launch.to_payload(),
            "external_host": self.external_host.to_payload(),
            "local_speech": self.local_speech.to_payload(),
            "rex_integration": self.rex_integration.to_payload(),
            "plugins": [plugin.to_payload() for plugin in self.plugins],
        }
        if self.cache_key is not None:
            payload["cache_key"] = self.cache_key.to_payload()
        return scrub_mapping(payload)

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize the redacted readiness snapshot to deterministic JSON."""
        return json.dumps(self.to_payload(), sort_keys=True, indent=indent)

    def render_readiness_text(self) -> str:
        """Render a compact, plain-English, redacted ``/keys`` readiness summary."""
        return render_readiness_text(self)


class ReadinessCache:
    """In-memory readiness cache keyed on the 7-tuple ``ReadinessCacheKey`` with immediate invalidation."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._key: ReadinessCacheKey | None = None
        self._snapshot: ReadinessSnapshot | None = None
        self._invalidations: list[CacheInvalidationRecord] = []

    @property
    def has_cached(self) -> bool:
        with self._lock:
            return self._snapshot is not None

    @property
    def current_key(self) -> ReadinessCacheKey | None:
        with self._lock:
            return self._key

    @property
    def invalidation_history(self) -> tuple[CacheInvalidationRecord, ...]:
        with self._lock:
            return tuple(self._invalidations)

    @property
    def last_invalidation(self) -> CacheInvalidationRecord | None:
        with self._lock:
            return self._invalidations[-1] if self._invalidations else None

    def _record_key_change(self, old_key: ReadinessCacheKey, new_key: ReadinessCacheKey) -> None:
        changed = old_key.diff_fields(new_key)
        if not changed:
            return
        first_reason = _FIELD_INVALIDATION_REASONS.get(changed[0], InvalidationReason.MANUAL)
        detail = "cache key changed: " + ", ".join(changed)
        self._invalidations.append(
            CacheInvalidationRecord(
                reason=first_reason.value,
                invalidated_at=_utc_now(),
                changed_fields=changed,
                detail=detail,
            )
        )

    def get(self, key: ReadinessCacheKey) -> ReadinessSnapshot | None:
        """Return cached snapshot iff ``key`` matches exactly; otherwise invalidate stale state."""
        if not isinstance(key, ReadinessCacheKey):
            raise ReadinessValidationError("key must be a ReadinessCacheKey")
        with self._lock:
            if self._snapshot is None or self._key is None:
                return None
            if self._key == key:
                return self._snapshot
            self._record_key_change(self._key, key)
            self._key = None
            self._snapshot = None
            return None

    def put(self, key: ReadinessCacheKey, snapshot: ReadinessSnapshot) -> ReadinessSnapshot:
        """Cache ``snapshot`` under ``key``, invalidating any prior snapshot for a different key."""
        if not isinstance(key, ReadinessCacheKey):
            raise ReadinessValidationError("key must be a ReadinessCacheKey")
        if not isinstance(snapshot, ReadinessSnapshot):
            raise ReadinessValidationError("snapshot must be a ReadinessSnapshot")
        bound = snapshot if snapshot.cache_key == key else replace(snapshot, cache_key=key)
        with self._lock:
            if self._key is not None and self._key != key:
                self._record_key_change(self._key, key)
            self._key = key
            self._snapshot = bound
            return bound

    def get_or_observe(
        self,
        key: ReadinessCacheKey,
        observer: Callable[[], ReadinessSnapshot],
    ) -> tuple[ReadinessSnapshot, bool]:
        """Return ``(snapshot, cache_hit)``; runs ``observer`` strictly on cache miss or invalidation."""
        cached = self.get(key)
        if cached is not None:
            return cached, True
        observed = observer()
        return self.put(key, observed), False

    def invalidate(self, reason: InvalidationReason | str, *, detail: str | None = None) -> bool:
        """Immediately invalidate any cached readiness snapshot with an explicit reason."""
        normalized_reason = reason.value if isinstance(reason, InvalidationReason) else str(reason)
        with self._lock:
            had_entry = self._snapshot is not None
            self._key = None
            self._snapshot = None
            self._invalidations.append(
                CacheInvalidationRecord(
                    reason=normalized_reason,
                    invalidated_at=_utc_now(),
                    detail=detail,
                )
            )
            return had_entry

    def invalidate_on_logout(self) -> bool:
        """Invalidate cached readiness immediately on account logout."""
        return self.invalidate(InvalidationReason.LOGOUT, detail="account signed out")

    def invalidate_on_revoke(self) -> bool:
        """Invalidate cached readiness immediately on grant or host binding revocation."""
        return self.invalidate(InvalidationReason.REVOKE, detail="grant or host binding revoked")

    def invalidate_on_reattach(self) -> bool:
        """Invalidate cached readiness immediately on host or workspace reattach."""
        return self.invalidate(InvalidationReason.REATTACH, detail="host or workspace reattached")


# ---------------------------------------------------------------------------
# Pure Observational Dimension Builders
# ---------------------------------------------------------------------------


def build_account_route_readiness(
    *,
    configured_route: str = "synth_account",
    credential_present: bool = False,
    verified_principal: str | None = None,
    plan: str | None = None,
    allowance_remaining_micros: int | None = None,
    stale_or_unavailable: bool = False,
    reset_at: str | None = None,
    reason: str | None = None,
) -> AccountRouteReadiness:
    """Build an observational ``AccountRouteReadiness`` without performing network or auth side effects."""
    resolved_reason = reason
    if resolved_reason is None:
        if not credential_present:
            resolved_reason = "No active Synth account credential is present."
        elif stale_or_unavailable:
            resolved_reason = "Account status is stale or temporarily unavailable."
    return AccountRouteReadiness(
        configured_route=configured_route,
        credential_present=credential_present,
        verified_principal=verified_principal if credential_present else None,
        plan=plan if credential_present else None,
        allowance_remaining_micros=allowance_remaining_micros if credential_present else None,
        stale_or_unavailable=stale_or_unavailable,
        reset_at=reset_at if credential_present else None,
        reason=resolved_reason,
    )


def build_advisor_funding_readiness(
    account_route: AccountRouteReadiness,
    *,
    effective_grant: str | None = None,
    served_model: str | None = "inkling",
    remaining_cap_micros: int | None = None,
    revoked: bool = False,
    network_unavailable: bool = False,
    purchased_credits_micros: int | None = None,
) -> AdvisorFundingReadiness:
    """Derive ``AdvisorFundingReadiness`` observationally from account and funding state."""
    _require_bool(revoked, "revoked")
    _require_bool(network_unavailable, "network_unavailable")
    _require_optional_non_negative_int(purchased_credits_micros, "purchased_credits_micros")
    _require_optional_non_negative_int(remaining_cap_micros, "remaining_cap_micros")

    if revoked:
        return AdvisorFundingReadiness(
            effective_grant=None,
            served_model=served_model,
            remaining_cap_micros=0,
            status=AdvisorFundingStatus.REVOKED,
            reason="Advisor grant or host binding has been revoked.",
            next_action="Run `synth-code login` or reattach your host binding, then check `/keys`.",
        )

    if not account_route.credential_present:
        return AdvisorFundingReadiness(
            effective_grant=None,
            served_model=served_model,
            remaining_cap_micros=None,
            status=AdvisorFundingStatus.UNAUTHENTICATED,
            reason="Not signed in to a Synth account.",
            next_action="Run `synth-code login` to sign in. Text editing remains available locally.",
        )

    if network_unavailable or account_route.stale_or_unavailable:
        return AdvisorFundingReadiness(
            effective_grant=effective_grant,
            served_model=served_model,
            remaining_cap_micros=remaining_cap_micros,
            status=AdvisorFundingStatus.UNAVAILABLE,
            reason="Account or funding service is currently unavailable; allowance could not be verified.",
            next_action="Check network connectivity and retry `/keys` once back online.",
        )

    allowance = account_route.allowance_remaining_micros
    purchased = purchased_credits_micros if purchased_credits_micros is not None else 0
    if remaining_cap_micros is not None:
        effective_remaining = remaining_cap_micros
    elif allowance is not None:
        effective_remaining = allowance + purchased
    else:
        effective_remaining = purchased if purchased > 0 else None

    if effective_remaining == 0:
        reset_hint = f" (resets {account_route.reset_at})" if account_route.reset_at else ""
        return AdvisorFundingReadiness(
            effective_grant=effective_grant or "included_allowance",
            served_model=served_model,
            remaining_cap_micros=0,
            status=AdvisorFundingStatus.EXHAUSTED,
            reason=f"Included advisor allowance is exhausted{reset_hint}.",
            next_action="Wait for your allowance reset or add purchased credits in Synth.",
        )

    if effective_remaining is None:
        return AdvisorFundingReadiness(
            effective_grant=effective_grant,
            served_model=served_model,
            remaining_cap_micros=None,
            status=AdvisorFundingStatus.UNAVAILABLE,
            reason="Advisor funding balance could not be determined from observed account state.",
            next_action="Refresh your account status with `synth-code account` and retry `/keys`.",
        )

    grant_label = effective_grant
    if grant_label is None:
        if allowance is not None and allowance > 0:
            grant_label = "included_free" if (account_route.plan or "").lower() == "free" else "included_allowance"
        else:
            grant_label = "purchased_credits"

    return AdvisorFundingReadiness(
        effective_grant=grant_label,
        served_model=served_model,
        remaining_cap_micros=effective_remaining,
        status=AdvisorFundingStatus.READY,
        next_action=None,
        reason=None,
    )


def build_optimizer_launch_readiness(
    *,
    customer_api_key_present: bool,
    docker_available: bool,
    launch_consent_granted: bool,
    unavailable_reason: str | None = None,
) -> OptimizerLaunchReadiness:
    """Derive customer-key Hillclimb optimizer launch readiness independently of Free sign-in.

    A signed-in Free account with positive advisor allowance NEVER satisfies
    ``customer_api_key_present``.
    """
    _require_bool(customer_api_key_present, "customer_api_key_present")
    _require_bool(docker_available, "docker_available")
    _require_bool(launch_consent_granted, "launch_consent_granted")

    if unavailable_reason is not None and unavailable_reason.strip():
        return OptimizerLaunchReadiness(
            customer_api_key_present=customer_api_key_present,
            docker_available=docker_available,
            launch_consent_granted=launch_consent_granted,
            status=OptimizerLaunchStatus.UNAVAILABLE,
            reason=unavailable_reason,
            next_action="Resolve the local optimizer runtime issue and re-check `/keys`.",
        )

    if not customer_api_key_present:
        return OptimizerLaunchReadiness(
            customer_api_key_present=False,
            docker_available=docker_available,
            launch_consent_granted=launch_consent_granted,
            status=OptimizerLaunchStatus.MISSING_CUSTOMER_KEY,
            reason=(
                "A customer provider API key is required for local optimizer launches; "
                "signed-in advisor allowance does not fund Hillclimb runs."
            ),
            next_action="Configure a customer provider API key in `/keys` before launching optimization.",
        )

    if not docker_available:
        return OptimizerLaunchReadiness(
            customer_api_key_present=True,
            docker_available=False,
            launch_consent_granted=launch_consent_granted,
            status=OptimizerLaunchStatus.DOCKER_UNAVAILABLE,
            reason="Docker is not installed or the Docker daemon is not running.",
            next_action="Install or start Docker, then verify readiness with `/keys`.",
        )

    if not launch_consent_granted:
        return OptimizerLaunchReadiness(
            customer_api_key_present=True,
            docker_available=True,
            launch_consent_granted=False,
            status=OptimizerLaunchStatus.CONSENT_REQUIRED,
            reason="Explicit operator launch consent is required before starting a metered optimizer run.",
            next_action="Grant launch consent when starting the Hillclimb run.",
        )

    return OptimizerLaunchReadiness(
        customer_api_key_present=True,
        docker_available=True,
        launch_consent_granted=True,
        status=OptimizerLaunchStatus.READY,
        next_action=None,
        reason=None,
    )


def build_external_host_readiness(
    *,
    host_kind: str = "codex",
    registered: bool = False,
    binding_active: bool = False,
    generation: int = 0,
    revoked: bool = False,
    stale: bool = False,
    unavailable: bool = False,
) -> ExternalHostReadiness:
    """Derive ``ExternalHostReadiness`` for an external host (default: Codex)."""
    _require_bool(registered, "registered")
    _require_bool(binding_active, "binding_active")
    _require_non_negative_int(generation, "generation")
    _require_bool(revoked, "revoked")
    _require_bool(stale, "stale")
    _require_bool(unavailable, "unavailable")

    if unavailable:
        return ExternalHostReadiness(
            host_kind=host_kind,
            registered=registered,
            binding_active=False,
            generation=generation,
            status=ExternalHostStatus.UNAVAILABLE,
            reason=f"External host ({host_kind}) status could not be observed.",
            next_action=f"Check that {host_kind} is reachable and re-check `/keys`.",
        )

    if revoked:
        return ExternalHostReadiness(
            host_kind=host_kind,
            registered=registered,
            binding_active=False,
            generation=generation,
            status=ExternalHostStatus.REVOKED,
            reason=f"External host ({host_kind}) binding was revoked.",
            next_action=f"Reattach your {host_kind} host binding and verify with `/keys`.",
        )

    if not registered:
        return ExternalHostReadiness(
            host_kind=host_kind,
            registered=False,
            binding_active=False,
            generation=generation,
            status=ExternalHostStatus.UNREGISTERED,
            reason=f"External host ({host_kind}) is not registered for this workspace.",
            next_action=f"Register and attach the {host_kind} host integration to enable handoff.",
        )

    if stale or not binding_active or generation == 0:
        return ExternalHostReadiness(
            host_kind=host_kind,
            registered=True,
            binding_active=False,
            generation=generation,
            status=ExternalHostStatus.STALE,
            reason=f"External host ({host_kind}) binding is inactive or out of date.",
            next_action=f"Reattach {host_kind} to refresh the binding generation.",
        )

    return ExternalHostReadiness(
        host_kind=host_kind,
        registered=True,
        binding_active=True,
        generation=generation,
        status=ExternalHostStatus.READY,
        next_action=None,
        reason=None,
    )


def build_local_speech_readiness(
    *,
    on_device_supported: bool = True,
    microphone_permission: MicrophonePermission = MicrophonePermission.NOT_DETERMINED,
) -> LocalSpeechReadiness:
    """Derive ``LocalSpeechReadiness`` — strictly on-device, zero provider charge, text fallback always on."""
    _require_bool(on_device_supported, "on_device_supported")
    if not isinstance(microphone_permission, MicrophonePermission):
        microphone_permission = MicrophonePermission(microphone_permission)

    if not on_device_supported or microphone_permission is MicrophonePermission.UNSUPPORTED:
        return LocalSpeechReadiness(
            route=LocalSpeechRoute.UNAVAILABLE,
            microphone_permission=MicrophonePermission.UNSUPPORTED,
            network_fallback_disabled=True,
            provider_charge=LOCAL_SPEECH_PROVIDER_CHARGE,
            text_fallback_available=True,
            reason="On-device speech recognition is unsupported on this host; network fallback stays disabled.",
            next_action="Continue using text input (always available locally).",
        )

    if microphone_permission is MicrophonePermission.DENIED:
        return LocalSpeechReadiness(
            route=LocalSpeechRoute.ON_DEVICE_ONLY,
            microphone_permission=MicrophonePermission.DENIED,
            network_fallback_disabled=True,
            provider_charge=LOCAL_SPEECH_PROVIDER_CHARGE,
            text_fallback_available=True,
            reason="Microphone permission is denied; speech input is unavailable while text input remains active.",
            next_action="Grant microphone access in OS privacy settings or continue with text input.",
        )

    if microphone_permission is MicrophonePermission.NOT_DETERMINED:
        return LocalSpeechReadiness(
            route=LocalSpeechRoute.ON_DEVICE_ONLY,
            microphone_permission=MicrophonePermission.NOT_DETERMINED,
            network_fallback_disabled=True,
            provider_charge=LOCAL_SPEECH_PROVIDER_CHARGE,
            text_fallback_available=True,
            reason="Microphone permission has not been requested yet.",
            next_action="Allow microphone access when starting local dictation, or continue with text input.",
        )

    return LocalSpeechReadiness(
        route=LocalSpeechRoute.ON_DEVICE_ONLY,
        microphone_permission=MicrophonePermission.GRANTED,
        network_fallback_disabled=True,
        provider_charge=LOCAL_SPEECH_PROVIDER_CHARGE,
        text_fallback_available=True,
        next_action=None,
        reason=None,
    )


def build_rex_integration_readiness(
    *,
    installed: bool = False,
    api_revision: str | None = None,
    floating_layers_supported: bool = False,
    idempotent_split_supported: bool = False,
    unavailable_reason: str | None = None,
) -> RexIntegrationReadiness:
    """Derive ``RexIntegrationReadiness`` from observed Rex capability metadata."""
    _require_bool(installed, "installed")
    _require_bool(floating_layers_supported, "floating_layers_supported")
    _require_bool(idempotent_split_supported, "idempotent_split_supported")

    if unavailable_reason is not None and unavailable_reason.strip():
        return RexIntegrationReadiness(
            installed=installed,
            api_revision=api_revision,
            floating_layers_supported=floating_layers_supported,
            idempotent_split_supported=idempotent_split_supported,
            status=RexIntegrationStatus.UNAVAILABLE,
            reason=unavailable_reason,
            next_action="Run `synth-code rex doctor` to inspect Rex terminal integration.",
        )

    if not installed:
        return RexIntegrationReadiness(
            installed=False,
            api_revision=None,
            floating_layers_supported=False,
            idempotent_split_supported=False,
            status=RexIntegrationStatus.NOT_INSTALLED,
            reason="Rex terminal integration is not installed.",
            next_action="Install Rex (optional) or continue in your standard terminal.",
        )

    if floating_layers_supported and idempotent_split_supported and api_revision:
        return RexIntegrationReadiness(
            installed=True,
            api_revision=api_revision,
            floating_layers_supported=True,
            idempotent_split_supported=True,
            status=RexIntegrationStatus.READY,
            next_action=None,
            reason=None,
        )

    return RexIntegrationReadiness(
        installed=True,
        api_revision=api_revision,
        floating_layers_supported=floating_layers_supported,
        idempotent_split_supported=idempotent_split_supported,
        status=RexIntegrationStatus.PARTIAL,
        reason="Rex is installed, but optional floating-layer or idempotent-split capabilities are missing.",
        next_action="Update Rex and run `synth-code rex doctor` to enable full pane integration.",
    )


def observe_readiness_snapshot(
    *,
    account_route: AccountRouteReadiness,
    advisor_funding: AdvisorFundingReadiness | None = None,
    optimizer_launch: OptimizerLaunchReadiness | None = None,
    external_host: ExternalHostReadiness | None = None,
    local_speech: LocalSpeechReadiness | None = None,
    rex_integration: RexIntegrationReadiness | None = None,
    plugins: Sequence[PluginReadiness] = (),
    cache_key: ReadinessCacheKey | None = None,
    captured_at: str | None = None,
) -> ReadinessSnapshot:
    """Assemble a validated, secret-redacted ``ReadinessSnapshot`` strictly from observed inputs."""
    resolved_advisor = (
        advisor_funding if advisor_funding is not None else build_advisor_funding_readiness(account_route)
    )
    resolved_optimizer = (
        optimizer_launch
        if optimizer_launch is not None
        else build_optimizer_launch_readiness(
            customer_api_key_present=False,
            docker_available=False,
            launch_consent_granted=False,
        )
    )
    resolved_host = external_host if external_host is not None else build_external_host_readiness()
    resolved_speech = local_speech if local_speech is not None else build_local_speech_readiness()
    resolved_rex = rex_integration if rex_integration is not None else build_rex_integration_readiness()
    return ReadinessSnapshot(
        account_route=account_route,
        advisor_funding=resolved_advisor,
        optimizer_launch=resolved_optimizer,
        external_host=resolved_host,
        local_speech=resolved_speech,
        rex_integration=resolved_rex,
        plugins=tuple(plugins),
        captured_at=captured_at if captured_at is not None else _utc_now(),
        cache_key=cache_key,
    )


def render_readiness_text(snapshot: ReadinessSnapshot) -> str:
    """Render a compact, plain-English, strictly redacted ``/keys`` readiness overview."""
    if not isinstance(snapshot, ReadinessSnapshot):
        raise ReadinessValidationError("snapshot must be a ReadinessSnapshot")

    lines: list[str] = ["Readiness (/keys — observational, redacted)"]

    acct = snapshot.account_route
    principal = acct.verified_principal or "signed out"
    plan_text = f", plan={acct.plan}" if acct.plan else ""
    stale_text = " [stale/unavailable]" if acct.stale_or_unavailable else ""
    allowance_text = (
        f", allowance={_format_usd_from_micro_units(acct.allowance_remaining_micros)}"
        if acct.allowance_remaining_micros is not None
        else ""
    )
    lines.append(
        f"- Account route ({acct.configured_route}): {principal}{plan_text}{allowance_text}{stale_text}"
    )
    if acct.reason:
        lines.append(f"  why: {acct.reason}")

    adv = snapshot.advisor_funding
    adv_parts = [f"status={adv.status.value}"]
    if adv.effective_grant:
        adv_parts.append(f"grant={adv.effective_grant}")
    if adv.served_model:
        adv_parts.append(f"model={adv.served_model}")
    if adv.remaining_cap_micros is not None:
        adv_parts.append(f"remaining={_format_usd_from_micro_units(adv.remaining_cap_micros)}")
    lines.append("- Advisor funding: " + ", ".join(adv_parts))
    if adv.reason:
        lines.append(f"  why: {adv.reason}")
    if adv.next_action:
        lines.append(f"  next: {adv.next_action}")

    opt = snapshot.optimizer_launch
    lines.append(
        "- Optimizer launch (customer key): "
        f"status={opt.status.value}, "
        f"customer_key={'yes' if opt.customer_api_key_present else 'no'}, "
        f"docker={'yes' if opt.docker_available else 'no'}, "
        f"consent={'yes' if opt.launch_consent_granted else 'no'}"
    )
    if opt.reason:
        lines.append(f"  why: {opt.reason}")
    if opt.next_action:
        lines.append(f"  next: {opt.next_action}")

    host = snapshot.external_host
    lines.append(
        f"- External host ({host.host_kind}): "
        f"status={host.status.value}, "
        f"registered={'yes' if host.registered else 'no'}, "
        f"binding={'active' if host.binding_active else 'inactive'}, "
        f"gen={host.generation}"
    )
    if host.reason:
        lines.append(f"  why: {host.reason}")
    if host.next_action:
        lines.append(f"  next: {host.next_action}")

    speech = snapshot.local_speech
    lines.append(
        f"- Local speech: route={speech.route.value}, "
        f"mic={speech.microphone_permission.value}, "
        f"charge={speech.provider_charge}, "
        f"text_fallback=available"
    )
    if speech.reason:
        lines.append(f"  why: {speech.reason}")
    if speech.next_action:
        lines.append(f"  next: {speech.next_action}")

    rex = snapshot.rex_integration
    rev_text = f", api_rev={rex.api_revision}" if rex.api_revision else ""
    lines.append(
        f"- Rex integration: status={rex.status.value}, "
        f"installed={'yes' if rex.installed else 'no'}{rev_text}, "
        f"floating_layers={'yes' if rex.floating_layers_supported else 'no'}, "
        f"idempotent_split={'yes' if rex.idempotent_split_supported else 'no'}"
    )
    if rex.reason:
        lines.append(f"  why: {rex.reason}")
    if rex.next_action:
        lines.append(f"  next: {rex.next_action}")

    if snapshot.plugins:
        lines.append("- Plugins:")
        for plugin in snapshot.plugins:
            scope_tag = "experimental" if plugin.experimental else "standard"
            lines.append(
                f"  * {plugin.name} ({scope_tag}): status={plugin.status.value}, "
                f"authority={plugin.data_authority}"
            )
            if plugin.next_action:
                lines.append(f"    next: {plugin.next_action}")
    else:
        lines.append("- Plugins: none reported")

    return scrub_secret_text("\n".join(lines))


# ---------------------------------------------------------------------------
# /experimental Local Experiment Catalog (SUB-243)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StandardPluginEntry:
    """Entry exposed in standard ``/plugins`` (always includes ``gepa-ai``)."""

    plugin_id: str
    title: str
    available: bool
    enabled: bool
    data_authority: str
    summary: str
    next_action: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "plugin_id", _scrub_required_text(self.plugin_id, "plugin_id"))
        object.__setattr__(self, "title", _scrub_required_text(self.title, "title"))
        _require_bool(self.available, "available")
        _require_bool(self.enabled, "enabled")
        object.__setattr__(self, "data_authority", _scrub_required_text(self.data_authority, "data_authority"))
        object.__setattr__(self, "summary", _scrub_required_text(self.summary, "summary"))
        object.__setattr__(self, "next_action", _scrub_optional_text(self.next_action, "next_action"))

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "plugin_id": self.plugin_id,
            "title": self.title,
            "available": self.available,
            "enabled": self.enabled,
            "data_authority": self.data_authority,
            "summary": self.summary,
        }
        if self.next_action is not None:
            payload["next_action"] = self.next_action
        return scrub_mapping(payload)


@dataclass(frozen=True, slots=True)
class ExperimentPrerequisite:
    """Single observed prerequisite for a local experiment."""

    name: str
    satisfied: bool
    detail: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _scrub_required_text(self.name, "name"))
        _require_bool(self.satisfied, "satisfied")
        object.__setattr__(self, "detail", _scrub_required_text(self.detail, "detail"))

    def to_payload(self) -> dict[str, Any]:
        return scrub_mapping({
            "name": self.name,
            "satisfied": self.satisfied,
            "detail": self.detail,
        })


@dataclass(frozen=True, slots=True)
class ExperimentEntry:
    """Entry in ``/experimental`` restricted strictly to supported local experiments."""

    experiment_id: str
    title: str
    state: ExperimentState
    data_authority: str
    why: str
    next_action: str | None = None
    scope: Literal["local_only"] = "local_only"
    prerequisites: tuple[ExperimentPrerequisite, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "experiment_id", validate_experiment_id(self.experiment_id))
        object.__setattr__(self, "title", _scrub_required_text(self.title, "title"))
        if not isinstance(self.state, ExperimentState):
            try:
                object.__setattr__(self, "state", ExperimentState(self.state))
            except ValueError as exc:
                raise ReadinessValidationError(f"invalid experiment state: {self.state!r}") from exc
        if self.scope != "local_only":
            raise UnsupportedExperimentError("only local_only experiments may appear in /experimental")
        object.__setattr__(self, "data_authority", _scrub_required_text(self.data_authority, "data_authority"))
        object.__setattr__(self, "why", _scrub_required_text(self.why, "why"))
        object.__setattr__(self, "next_action", _scrub_optional_text(self.next_action, "next_action"))
        prereqs = tuple(self.prerequisites)
        for item in prereqs:
            if not isinstance(item, ExperimentPrerequisite):
                raise ReadinessValidationError("every prerequisite must be an ExperimentPrerequisite")
        object.__setattr__(self, "prerequisites", prereqs)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "experiment_id": self.experiment_id,
            "title": self.title,
            "scope": self.scope,
            "state": self.state.value,
            "data_authority": self.data_authority,
            "why": self.why,
            "next_action": self.next_action,
            "prerequisites": [item.to_payload() for item in self.prerequisites],
        }
        return scrub_mapping(payload)


@dataclass(frozen=True, slots=True)
class HillclimbGepaProbe:
    """Pure observational probe inputs for the local ``hillclimb-gepa`` experiment."""

    opt_in_enabled: bool = False
    installed: bool = True
    docker_available: bool = True
    python_available: bool = True
    python_version_compatible: bool = True
    customer_api_key_present: bool = False
    incompatibility_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LocalIndexProbe:
    """Pure observational probe inputs for the local ``local-index`` experiment."""

    opt_in_enabled: bool = False
    installed: bool = True
    python_available: bool = True
    snapshot_present: bool = True
    snapshot_readable: bool = True
    incompatibility_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ExperimentalCatalog:
    """Bounded ``/experimental`` local experiment catalog paired with standard ``/plugins``."""

    experiments_enabled: bool = False
    standard_plugins: tuple[StandardPluginEntry, ...] = ()
    experiments: tuple[ExperimentEntry, ...] = ()
    schema: str = EXPERIMENTAL_CATALOG_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != EXPERIMENTAL_CATALOG_SCHEMA:
            raise ReadinessValidationError(f"schema must be {EXPERIMENTAL_CATALOG_SCHEMA!r}")
        _require_bool(self.experiments_enabled, "experiments_enabled")

        standard = tuple(self.standard_plugins)
        for plugin in standard:
            if not isinstance(plugin, StandardPluginEntry):
                raise ReadinessValidationError("every standard_plugins entry must be a StandardPluginEntry")
            if plugin.plugin_id in _SUPPORTED_EXPERIMENT_SET:
                raise ReadinessValidationError(
                    f"experimental entry {plugin.plugin_id!r} must not appear in standard /plugins"
                )
        if "gepa-ai" not in {plugin.plugin_id for plugin in standard}:
            raise ReadinessValidationError("standard /plugins catalog must expose 'gepa-ai'")
        object.__setattr__(self, "standard_plugins", standard)

        exps = tuple(self.experiments)
        for entry in exps:
            if not isinstance(entry, ExperimentEntry):
                raise ReadinessValidationError("every experiments entry must be an ExperimentEntry")
        ids = tuple(entry.experiment_id for entry in exps)
        if ids != SUPPORTED_EXPERIMENT_IDS:
            raise UnsupportedExperimentError(
                f"/experimental must expose exactly {SUPPORTED_EXPERIMENT_IDS!r}; got {ids!r}"
            )
        if not self.experiments_enabled:
            for entry in exps:
                if entry.state is ExperimentState.ENABLED:
                    raise ReadinessValidationError(
                        f"experiment {entry.experiment_id!r} cannot be enabled while experiments_enabled is False"
                    )
        object.__setattr__(self, "experiments", exps)

    def get_experiment(self, experiment_id: str) -> ExperimentEntry:
        """Look up one supported local experiment by id; refuses unsupported ids."""
        validated = validate_experiment_id(experiment_id)
        for entry in self.experiments:
            if entry.experiment_id == validated:
                return entry
        raise UnsupportedExperimentError(f"experiment {validated!r} not present in catalog")

    def plugin_readiness_entries(self) -> tuple[PluginReadiness, ...]:
        """Project standard plugins and local experiments into ``PluginReadiness`` records."""
        items: list[PluginReadiness] = []
        for plugin in self.standard_plugins:
            if not plugin.available:
                status = PluginStatus.MISSING
            elif plugin.enabled:
                status = PluginStatus.READY
            else:
                status = PluginStatus.DISABLED
            items.append(
                PluginReadiness(
                    name=plugin.plugin_id,
                    available=plugin.available,
                    enabled=plugin.enabled,
                    status=status,
                    data_authority=plugin.data_authority,
                    experimental=False,
                    summary=plugin.summary,
                    next_action=plugin.next_action,
                )
            )
        state_map = {
            ExperimentState.ENABLED: PluginStatus.READY,
            ExperimentState.DISABLED: PluginStatus.DISABLED,
            ExperimentState.MISSING: PluginStatus.MISSING,
            ExperimentState.INCOMPATIBLE: PluginStatus.INCOMPATIBLE,
        }
        for exp in self.experiments:
            items.append(
                PluginReadiness(
                    name=exp.experiment_id,
                    available=exp.state not in (ExperimentState.MISSING, ExperimentState.INCOMPATIBLE),
                    enabled=exp.state is ExperimentState.ENABLED,
                    status=state_map[exp.state],
                    data_authority=exp.data_authority,
                    experimental=True,
                    summary=exp.why,
                    next_action=exp.next_action,
                )
            )
        return tuple(items)

    def to_payload(self) -> dict[str, Any]:
        """Return deterministic, secret-scrubbed payload matching ``synth.experimental-catalog.v1``."""
        return scrub_mapping({
            "schema": self.schema,
            "experiments_enabled": self.experiments_enabled,
            "supported_experiment_ids": list(SUPPORTED_EXPERIMENT_IDS),
            "standard_plugins": [plugin.to_payload() for plugin in self.standard_plugins],
            "experiments": [entry.to_payload() for entry in self.experiments],
        })

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize the catalog to deterministic JSON."""
        return json.dumps(self.to_payload(), sort_keys=True, indent=indent)

    def render_experimental_text(self) -> str:
        """Render a compact human summary for ``/experimental``."""
        return render_experimental_text(self)

    def render_plugins_text(self) -> str:
        """Render the standard ``/plugins`` view (exposes ``gepa-ai``, never experimental items)."""
        lines = ["Standard plugins (/plugins)"]
        for plugin in self.standard_plugins:
            state = "enabled" if (plugin.available and plugin.enabled) else (
                "missing" if not plugin.available else "disabled"
            )
            lines.append(
                f"- {plugin.plugin_id}: state={state}, authority={plugin.data_authority} — {plugin.summary}"
            )
            if plugin.next_action:
                lines.append(f"  next: {plugin.next_action}")
        return scrub_secret_text("\n".join(lines))


def _evaluate_hillclimb_gepa(
    experiments_enabled: bool,
    probe: HillclimbGepaProbe,
) -> ExperimentEntry:
    prereqs = (
        ExperimentPrerequisite(
            name="hillclimb_pack",
            satisfied=probe.installed,
            detail="installed" if probe.installed else "missing local hillclimb-gepa pack",
        ),
        ExperimentPrerequisite(
            name="docker",
            satisfied=probe.docker_available,
            detail="available" if probe.docker_available else "Docker daemon unavailable",
        ),
        ExperimentPrerequisite(
            name="python",
            satisfied=probe.python_available and probe.python_version_compatible,
            detail=(
                "compatible"
                if (probe.python_available and probe.python_version_compatible)
                else ("Python runtime missing" if not probe.python_available else "incompatible Python version")
            ),
        ),
        ExperimentPrerequisite(
            name="customer_api_key",
            satisfied=probe.customer_api_key_present,
            detail=(
                "configured"
                if probe.customer_api_key_present
                else "not configured (required before launching runs)"
            ),
        ),
    )

    if not probe.installed:
        return ExperimentEntry(
            experiment_id="hillclimb-gepa",
            title="Hillclimb GEPA (local)",
            state=ExperimentState.MISSING,
            data_authority="local_workspace_hillclimb",
            why="Local hillclimb-gepa runtime or pack is not installed.",
            next_action="Install the local hillclimb-gepa pack, then re-check `/experimental`.",
            prerequisites=prereqs,
        )

    incompat_parts: list[str] = []
    if probe.incompatibility_reason and probe.incompatibility_reason.strip():
        incompat_parts.append(scrub_secret_text(probe.incompatibility_reason.strip()))
    if not probe.docker_available:
        incompat_parts.append("Docker is not available")
    if not probe.python_available:
        incompat_parts.append("Python runtime is unavailable")
    elif not probe.python_version_compatible:
        incompat_parts.append("Python version is incompatible")

    if incompat_parts:
        return ExperimentEntry(
            experiment_id="hillclimb-gepa",
            title="Hillclimb GEPA (local)",
            state=ExperimentState.INCOMPATIBLE,
            data_authority="local_workspace_hillclimb",
            why="Incompatible local environment: " + "; ".join(incompat_parts) + ".",
            next_action=(
                "Install or start Docker and ensure a compatible Python 3.11+ runtime, "
                "then re-check `/experimental`."
            ),
            prerequisites=prereqs,
        )

    if not experiments_enabled or not probe.opt_in_enabled:
        why = (
            "Local experiments are off by default; hillclimb-gepa is disabled."
            if not experiments_enabled
            else "hillclimb-gepa is not enabled in local experimental settings."
        )
        return ExperimentEntry(
            experiment_id="hillclimb-gepa",
            title="Hillclimb GEPA (local)",
            state=ExperimentState.DISABLED,
            data_authority="local_workspace_hillclimb",
            why=why,
            next_action="Enable local experiments and opt in to `hillclimb-gepa` via `/experimental`.",
            prerequisites=prereqs,
        )

    launch_hint = (
        None
        if probe.customer_api_key_present
        else "Configure a customer provider API key in `/keys` before launching runs."
    )
    return ExperimentEntry(
        experiment_id="hillclimb-gepa",
        title="Hillclimb GEPA (local)",
        state=ExperimentState.ENABLED,
        data_authority="local_workspace_hillclimb",
        why="Local hillclimb-gepa experiment is enabled and local runtime prerequisites are satisfied.",
        next_action=launch_hint,
        prerequisites=prereqs,
    )


def _evaluate_local_index(
    experiments_enabled: bool,
    probe: LocalIndexProbe,
) -> ExperimentEntry:
    prereqs = (
        ExperimentPrerequisite(
            name="local_index_module",
            satisfied=probe.installed,
            detail="installed" if probe.installed else "missing local-index reader",
        ),
        ExperimentPrerequisite(
            name="python",
            satisfied=probe.python_available,
            detail="available" if probe.python_available else "Python runtime unavailable",
        ),
        ExperimentPrerequisite(
            name="local_snapshot",
            satisfied=probe.snapshot_present and probe.snapshot_readable,
            detail=(
                "readable"
                if (probe.snapshot_present and probe.snapshot_readable)
                else ("missing snapshot" if not probe.snapshot_present else "snapshot unreadable")
            ),
        ),
    )

    if not probe.installed:
        return ExperimentEntry(
            experiment_id="local-index",
            title="Local Index (read-only workspace ledger)",
            state=ExperimentState.MISSING,
            data_authority="workspace_sqlite_ledger",
            why="Local index reader is not installed.",
            next_action="Install the local-index component, then re-check `/experimental`.",
            prerequisites=prereqs,
        )

    if not probe.snapshot_present:
        return ExperimentEntry(
            experiment_id="local-index",
            title="Local Index (read-only workspace ledger)",
            state=ExperimentState.MISSING,
            data_authority="workspace_sqlite_ledger",
            why="No owner-selected local index snapshot or workspace ledger is present.",
            next_action="Select or create a local workspace ledger snapshot, then re-check `/experimental`.",
            prerequisites=prereqs,
        )

    incompat_parts: list[str] = []
    if probe.incompatibility_reason and probe.incompatibility_reason.strip():
        incompat_parts.append(scrub_secret_text(probe.incompatibility_reason.strip()))
    if not probe.python_available:
        incompat_parts.append("Python runtime is unavailable")
    if not probe.snapshot_readable:
        incompat_parts.append("local index snapshot is unreadable or corrupt")

    if incompat_parts:
        return ExperimentEntry(
            experiment_id="local-index",
            title="Local Index (read-only workspace ledger)",
            state=ExperimentState.INCOMPATIBLE,
            data_authority="workspace_sqlite_ledger",
            why="Incompatible local index environment: " + "; ".join(incompat_parts) + ".",
            next_action=(
                "Verify the local snapshot file is readable and Python 3.11+ is available, "
                "then re-check `/experimental`."
            ),
            prerequisites=prereqs,
        )

    if not experiments_enabled or not probe.opt_in_enabled:
        why = (
            "Local experiments are off by default; local-index is disabled."
            if not experiments_enabled
            else "local-index is not enabled in local experimental settings."
        )
        return ExperimentEntry(
            experiment_id="local-index",
            title="Local Index (read-only workspace ledger)",
            state=ExperimentState.DISABLED,
            data_authority="workspace_sqlite_ledger",
            why=why,
            next_action="Enable local experiments and opt in to `local-index` via `/experimental`.",
            prerequisites=prereqs,
        )

    return ExperimentEntry(
        experiment_id="local-index",
        title="Local Index (read-only workspace ledger)",
        state=ExperimentState.ENABLED,
        data_authority="workspace_sqlite_ledger",
        why="Local read-only index experiment is enabled and the workspace snapshot is readable.",
        next_action=None,
        prerequisites=prereqs,
    )


def build_experimental_catalog(
    *,
    experiments_enabled: bool = False,
    hillclimb: HillclimbGepaProbe | None = None,
    local_index: LocalIndexProbe | None = None,
    gepa_ai_available: bool = True,
    gepa_ai_enabled: bool = True,
    extra_standard_plugins: Sequence[StandardPluginEntry] = (),
    requested_experiments: Sequence[str] = (),
) -> ExperimentalCatalog:
    """Build the bounded ``/experimental`` catalog and standard ``/plugins`` view.

    With ``experiments_enabled=False`` (default), standard ``/plugins`` exposes ``gepa-ai``
    and ``/experimental`` exposes only ``hillclimb-gepa`` and ``local-index``. Passing any
    unsupported experiment id in ``requested_experiments`` raises ``UnsupportedExperimentError``.
    """
    _require_bool(experiments_enabled, "experiments_enabled")
    _require_bool(gepa_ai_available, "gepa_ai_available")
    _require_bool(gepa_ai_enabled, "gepa_ai_enabled")

    for requested in requested_experiments:
        validate_experiment_id(requested)

    hillclimb_probe = hillclimb if hillclimb is not None else HillclimbGepaProbe()
    local_index_probe = local_index if local_index is not None else LocalIndexProbe()

    gepa_entry = StandardPluginEntry(
        plugin_id="gepa-ai",
        title="GEPA AI",
        available=gepa_ai_available,
        enabled=gepa_ai_enabled and gepa_ai_available,
        data_authority="bundled_pack",
        summary="Standard prompt and program optimization callbacks and Glyph views.",
        next_action=(
            None
            if gepa_ai_available
            else "Reinstall synth-code to restore the bundled `gepa-ai` pack."
        ),
    )

    standard_plugins: list[StandardPluginEntry] = [gepa_entry]
    seen_standard = {"gepa-ai"}
    for extra in extra_standard_plugins:
        if extra.plugin_id in seen_standard:
            continue
        seen_standard.add(extra.plugin_id)
        standard_plugins.append(extra)

    experiments = (
        _evaluate_hillclimb_gepa(experiments_enabled, hillclimb_probe),
        _evaluate_local_index(experiments_enabled, local_index_probe),
    )

    return ExperimentalCatalog(
        experiments_enabled=experiments_enabled,
        standard_plugins=tuple(standard_plugins),
        experiments=experiments,
    )


def render_experimental_text(catalog: ExperimentalCatalog) -> str:
    """Render a compact, plain-English ``/experimental`` local experiment catalog."""
    if not isinstance(catalog, ExperimentalCatalog):
        raise ReadinessValidationError("catalog must be an ExperimentalCatalog")

    mode_label = "ON" if catalog.experiments_enabled else "OFF (default)"
    lines = [
        f"Local Experiments (/experimental — mode: {mode_label})",
        "Standard /plugins includes: " + ", ".join(p.plugin_id for p in catalog.standard_plugins),
    ]
    for entry in catalog.experiments:
        lines.append(
            f"- {entry.experiment_id} [{entry.state.value}] ({entry.scope}, authority={entry.data_authority})"
        )
        lines.append(f"  why: {entry.why}")
        if entry.next_action:
            lines.append(f"  next: {entry.next_action}")
    return scrub_secret_text("\n".join(lines))
