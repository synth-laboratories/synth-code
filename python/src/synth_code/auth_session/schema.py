"""Typed client auth-session contract (`synth.auth-session.v1`) and redaction."""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

__all__ = [
    "INTERACTION_MODES",
    "OPERATIONS",
    "PROVIDERS",
    "SCHEMA_VERSION",
    "SHARED_SDK_LOGOUT_SCOPE",
    "SURFACES",
    "AttemptStartedEvent",
    "AuthContractError",
    "AuthOperation",
    "AuthProvider",
    "AuthSessionRequest",
    "AuthSurface",
    "BeginRequest",
    "CancelRequest",
    "ChatGPTProfileChoice",
    "DeviceChallengeEvent",
    "DoctorRequest",
    "EnsureRequest",
    "FinalAuthEvent",
    "FundingKind",
    "InteractionMode",
    "NotificationEvent",
    "ProfileMode",
    "ProviderSnapshot",
    "ReasonCategory",
    "RecoveryState",
    "RetryAction",
    "RevocationState",
    "SignOutRequest",
    "StatusRequest",
    "contains_unredacted_secret",
    "parse_request",
    "redact_event_for_log",
]

SCHEMA_VERSION = "synth.auth-session.v1"
PROVIDERS: tuple[str, ...] = ("synth", "chatgpt")
SURFACES: tuple[str, ...] = ("desktop", "tui", "cli", "isolated")
INTERACTION_MODES: tuple[str, ...] = ("browser_pkce", "device_code", "auto")
OPERATIONS: tuple[str, ...] = ("status", "begin", "cancel", "ensure", "sign-out", "doctor")

SHARED_SDK_LOGOUT_SCOPE: dict[str, Any] = {
    "affects_shared_synth_sdk_store": True,
    "shared_store_description": "Synth OAuth credentials for this origin are shared with the Synth SDK CLI.",
    "preserves_threads": True,
    "preserves_unrelated_providers": True,
    "preserves_external_codex_sessions": True,
}


class AuthProvider(StrEnum):
    SYNTH = "synth"
    CHATGPT = "chatgpt"


class AuthSurface(StrEnum):
    DESKTOP = "desktop"
    TUI = "tui"
    CLI = "cli"
    ISOLATED = "isolated"


class InteractionMode(StrEnum):
    BROWSER_PKCE = "browser_pkce"
    DEVICE_CODE = "device_code"
    AUTO = "auto"


class AuthOperation(StrEnum):
    STATUS = "status"
    BEGIN = "begin"
    CANCEL = "cancel"
    ENSURE = "ensure"
    SIGN_OUT = "sign-out"
    DOCTOR = "doctor"


class ProfileMode(StrEnum):
    PRODUCTION = "production"
    DEV_AGAINST_PROD = "dev_against_prod"
    STAGING = "staging"
    ISOLATED = "isolated"


class ChatGPTProfileChoice(StrEnum):
    SYNTH_PROFILE = "sign_in_synth_profile"
    EXTERNAL_CODEX = "use_external_codex"


class ReasonCategory(StrEnum):
    OK = "ok"
    VERIFY_EMAIL = "verify_email"
    SELECT_ELIGIBLE_ORG = "select_eligible_org"
    MISSING_SCOPE = "missing_scope"
    WAIT_FOR_RESET = "wait_for_reset"
    RETRY_LATER = "retry_later"
    ACCOUNT_ONLY_CONSENT = "account_only_consent"
    REVOKED = "revoked"
    NETWORK_FAILURE = "network_failure"
    UNAVAILABLE_MODEL = "unavailable_model"
    SIGN_IN_NOT_REMOVED = "sign_in_not_removed"


class RetryAction(StrEnum):
    NONE = "none"
    SIGN_IN = "sign_in"
    RETRY = "retry"
    WAIT_FOR_RESET = "wait_for_reset"
    VERIFY_EMAIL = "verify_email"
    SELECT_ORG = "select_org"
    RECONSENT_SCOPES = "reconsent_scopes"
    ENABLE_INFERENCE_GRANT = "enable_inference_grant"
    CHOOSE_MODEL = "choose_model"
    RETRY_SIGN_OUT = "retry_sign_out"


class RevocationState(StrEnum):
    CONFIRMED = "confirmed"
    INCOMPLETE = "incomplete"
    UNCERTAIN = "uncertain"
    NOT_APPLICABLE = "not_applicable"


class FundingKind(StrEnum):
    NONE = "none"
    SYNTH_FREE = "synth_free"
    SYNTH_PAID = "synth_paid"
    CHATGPT_SUBSCRIPTION = "chatgpt_subscription"
    CONFIGURED = "configured"
    UNKNOWN = "unknown"


class RecoveryState(StrEnum):
    NONE = "none"
    SIGN_IN_REQUIRED = "sign_in_required"
    GRANT_REQUIRED = "grant_required"
    RECONSENT_REQUIRED = "reconsent_required"
    WAIT_FOR_RESET = "wait_for_reset"
    ACCOUNT_ACTION_REQUIRED = "account_action_required"
    INCOMPLETE_REVOCATION = "incomplete_revocation"
    TRANSIENT_FAILURE = "transient_failure"


class AuthContractError(ValueError):
    """Typed refusal for invalid or rejected auth-session contract requests."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class StatusRequest(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    operation: Literal["status"] = "status"
    provider: AuthProvider | None = None
    profile: str | None = None


class BeginRequest(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    operation: Literal["begin"] = "begin"
    provider: AuthProvider
    surface: AuthSurface
    interaction_mode: InteractionMode = InteractionMode.AUTO
    account_only: bool = False
    renew: bool = False
    with_index: bool = False
    profile: str | None = None
    chatgpt_profile_choice: ChatGPTProfileChoice | None = None
    role: str = "core"
    model: str | None = None
    tier: str | None = None


class CancelRequest(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    operation: Literal["cancel"] = "cancel"
    attempt_id: str = Field(min_length=1)


class EnsureRequest(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    operation: Literal["ensure"] = "ensure"
    provider: AuthProvider
    role: str = "core"
    model: str | None = None
    tier: str | None = None
    allow_paid: bool = False
    respect_account_only: bool = True
    profile: str | None = None


class SignOutRequest(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    operation: Literal["sign-out"] = "sign-out"
    provider: AuthProvider
    profile: str | None = None
    confirm_shared_sdk_logout: bool = True


class DoctorRequest(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    operation: Literal["doctor"] = "doctor"
    provider: AuthProvider | None = None
    live: bool = False
    role: str = "core"
    model: str | None = None
    tier: str | None = None
    profile: str | None = None


AuthSessionRequest = (
    StatusRequest
    | BeginRequest
    | CancelRequest
    | EnsureRequest
    | SignOutRequest
    | DoctorRequest
)

_REQUEST_MODELS: Mapping[str, type[_StrictModel]] = {
    AuthOperation.STATUS.value: StatusRequest,
    AuthOperation.BEGIN.value: BeginRequest,
    AuthOperation.CANCEL.value: CancelRequest,
    AuthOperation.ENSURE.value: EnsureRequest,
    AuthOperation.SIGN_OUT.value: SignOutRequest,
    AuthOperation.DOCTOR.value: DoctorRequest,
}


def _coerce_enum_inputs(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Convert valid wire string values to their StrEnum types under strict validation."""
    data = dict(raw)
    enum_fields: tuple[tuple[str, type[StrEnum]], ...] = (
        ("provider", AuthProvider),
        ("surface", AuthSurface),
        ("interaction_mode", InteractionMode),
        ("chatgpt_profile_choice", ChatGPTProfileChoice),
    )
    for field_name, enum_cls in enum_fields:
        value = data.get(field_name)
        if isinstance(value, str):
            try:
                data[field_name] = enum_cls(value)
            except ValueError as error:
                raise AuthContractError(
                    f"invalid_{field_name}",
                    f"Unsupported {field_name} value.",
                ) from error
    return data


def parse_request(raw: Mapping[str, Any]) -> AuthSessionRequest:
    """Strictly parse and validate one `synth.auth-session.v1` request payload."""
    if not isinstance(raw, Mapping):
        raise AuthContractError("invalid_request", "Auth session request must be a JSON object.")
    version = raw.get("schema_version")
    if version != SCHEMA_VERSION:
        raise AuthContractError(
            "unsupported_schema_version",
            f"Expected schema_version {SCHEMA_VERSION}.",
        )
    operation = raw.get("operation")
    if not isinstance(operation, str) or operation not in _REQUEST_MODELS:
        raise AuthContractError("unknown_operation", "Unsupported auth session operation.")
    coerced = _coerce_enum_inputs(raw)
    model_cls = _REQUEST_MODELS[operation]
    try:
        return model_cls.model_validate(coerced)  # type: ignore[return-value]
    except ValidationError as error:
        first = error.errors()[0] if error.errors() else {}
        err_type = first.get("type", "validation_error")
        if err_type == "extra_forbidden":
            raise AuthContractError(
                "unknown_field",
                "Unknown field in auth session request.",
            ) from error
        raise AuthContractError(
            "invalid_request",
            "Auth session request failed schema validation.",
        ) from error


class AttemptStartedEvent(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    event_type: Literal["attempt_started"] = "attempt_started"
    attempt_id: str
    provider: AuthProvider
    surface: AuthSurface
    interaction_mode: InteractionMode
    coalesced: bool = False


class DeviceChallengeEvent(_StrictModel):
    """Transient RFC 8628 challenge emitted only over the private pipe, never logged."""

    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    event_type: Literal["device_challenge"] = "device_challenge"
    attempt_id: str
    provider: AuthProvider
    verification_uri: str
    user_code: str
    expires_at: str
    transient: Literal[True] = True


class NotificationEvent(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    event_type: Literal["invalidation"] = "invalidation"
    provider: AuthProvider
    account_generation: int
    reason: str
    revocation_state: RevocationState


class ProviderSnapshot(_StrictModel):
    provider: AuthProvider
    authenticated: bool
    identity_label: str | None = None
    profile_name: str
    profile_mode: ProfileMode
    origin: str
    organization_id: str | None = None
    organization_name: str | None = None
    plan: str | None = None
    inference_grant: str
    effective_model_eligibility: list[str] = Field(default_factory=list)
    funding: FundingKind
    allowance_state: str = "unknown"
    allowance_resumes_at: str | None = None
    expires_at: float | None = None
    last_verified_at: str | None = None
    account_generation: int = 1
    recovery_state: RecoveryState = RecoveryState.NONE
    reason_category: ReasonCategory = ReasonCategory.OK
    core_reason_category: str | None = None
    request_id: str | None = None
    retry_action: RetryAction = RetryAction.NONE
    ready: bool = False
    account_only_consent: bool = False
    chatgpt_profile_source: str | None = None
    external_codex_detected: bool | None = None
    external_codex_choices: list[str] | None = None
    shared_sdk_logout_scope: dict[str, Any] | None = None


class FinalAuthEvent(_StrictModel):
    schema_version: Literal["synth.auth-session.v1"] = SCHEMA_VERSION
    event_type: Literal["final"] = "final"
    operation: AuthOperation
    provider: AuthProvider | None = None
    attempt_id: str | None = None
    authenticated: bool
    inference_grant: str
    effective_model_eligibility: list[str] = Field(default_factory=list)
    funding: FundingKind
    reason_category: ReasonCategory
    core_reason_category: str | None = None
    request_id: str | None = None
    retry_action: RetryAction
    ready: bool
    requested_role: str | None = None
    requested_model: str | None = None
    requested_tier: str | None = None
    account_generation: int = 1
    organization_id: str | None = None
    local_cleaned_up: bool | None = None
    remote_revocation: RevocationState | None = None
    revocation_complete: bool | None = None
    shared_sdk_logout_scope: dict[str, Any] | None = None
    side_grant: dict[str, str] | None = None
    """Sign-out only: what became of this machine's side grant (`side_grant_retire.Retired`)."""
    inference_verified: bool | None = None
    live_check: bool | None = None
    cancelled: bool | None = None
    discarded_stale: bool | None = None
    coalesced: bool | None = None
    providers: dict[str, ProviderSnapshot] | None = None
    detail: str | None = None


_SECRET_KEYS = frozenset(
    {
        "access_token",
        "refresh_token",
        "session_token",
        "id_token",
        "api_key",
        "authorization",
        "bearer",
        "code_verifier",
        "client_secret",
        "device_code",
        "user_code",
        "email",
        "user_id",
        "phone",
        "full_name",
    }
)
_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,}\b"),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
)


def _redact_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.lower() in _SECRET_KEYS:
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = _redact_value(item)
        return cleaned
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    if isinstance(value, str):
        text = value
        for pattern in _SECRET_VALUE_PATTERNS:
            text = pattern.sub("[REDACTED]", text)
        return text
    return value


def redact_event_for_log(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep-copied, secret- and PII-redacted dict safe for logs and telemetry."""
    redacted = _redact_value(payload)
    assert isinstance(redacted, dict)
    return redacted


def contains_unredacted_secret(payload: object) -> bool:
    """Return True if a serialized event still carries unredacted secret keys or tokens."""
    if isinstance(payload, Mapping):
        for key, item in payload.items():
            key_low = str(key).lower()
            if key_low in _SECRET_KEYS and item not in (None, "", "[REDACTED]"):
                return True
            if contains_unredacted_secret(item):
                return True
        return False
    if isinstance(payload, (list, tuple)):
        return any(contains_unredacted_secret(item) for item in payload)
    if isinstance(payload, str):
        return any(pattern.search(payload) is not None for pattern in _SECRET_VALUE_PATTERNS)
    return False
