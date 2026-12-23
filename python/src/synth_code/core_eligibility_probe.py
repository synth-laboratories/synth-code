"""Read-only Core eligibility observation for the daemon's provider subprocess."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from . import account, enrollment
from .account_http import INKLING, AdapterCode, AdapterError, api
from .auth_session.classify import classify_error
from .auth_session.locking import AccountGenerationStore, ProviderStateRecord
from .auth_session.profiles import resolve_profile
from .auth_session.schema import AuthContractError, AuthProvider, ReasonCategory
from .edition import beta_env, qualification_shoal_origin
from .limits import LIMITS
from .shoal import EXPIRED_SESSION_CODES
from .synth_authority import AuthorityRefused

if TYPE_CHECKING:
    from synth_ai._auth_models import CredentialRecord

__all__ = [
    "AccountScope", "LocalAccount", "Observation", "inspect_scope", "managed_route", "observe", "read_local_account",
]

_REQUEST_BYTES_MAX = LIMITS.core_eligibility_request_bytes_max
_MODEL_LENGTH_MAX = LIMITS.core_eligibility_model_chars_max
_DENIAL_REASONS = frozenset({
    ReasonCategory.ACCOUNT_ONLY_CONSENT,
    ReasonCategory.MISSING_SCOPE,
    ReasonCategory.REVOKED,
    ReasonCategory.SELECT_ELIGIBLE_ORG,
    ReasonCategory.UNAVAILABLE_MODEL,
    ReasonCategory.VERIFY_EMAIL,
    ReasonCategory.WAIT_FOR_RESET,
})
_EXPLICIT_DENIAL_CODES = frozenset({
    "account_ineligible",
    "account_only_consent",
    "denied_scope",
    "entitlement_denied",
    "free_usage_account_ineligible",
    "inference_consent_required",
    "missing_scope",
    "model_disallowed",
    "model_unavailable",
    "plan_ineligible",
    "revoked",
    "select_eligible_org",
    "shoal_allowance_exhausted",
    *EXPIRED_SESSION_CODES,
    "shoal_enrollment_revoked",
    "shoal_session_scope_refused",
    "unavailable_model",
    "verify_email",
    "wait_for_reset",
    "weekly_allowance_exhausted",
})
_SCOPE_MISMATCH_CODES = frozenset({
    "account_org_mismatch", "funding_org_mismatch", "inference_origin_unpaired",
    "inference_principal_changed", "inference_principal_unconfirmed",
})
_MODEL_REFUSALS = {
    "allowance_exhausted": ReasonCategory.WAIT_FOR_RESET,
    "excluded": ReasonCategory.UNAVAILABLE_MODEL,
    "shut_down": ReasonCategory.UNAVAILABLE_MODEL,
    "unavailable": ReasonCategory.UNAVAILABLE_MODEL,
    "upgrade_required": ReasonCategory.SELECT_ELIGIBLE_ORG,
}


class _Source(StrEnum):
    SHOAL_SAVED_LEASE = "shoal_saved_lease"
    CORE_FREE_ELIGIBILITY = "core_free_eligibility"


class _Decision(StrEnum):
    UNKNOWN = "unknown"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class AccountScope:
    profile_name: str
    account_generation: int
    source: _Source
    source_revision: str


@dataclass(frozen=True, slots=True)
class Observation:
    decision: _Decision = _Decision.UNKNOWN
    scope: AccountScope | None = None
    reason_category: ReasonCategory | None = None


@dataclass(frozen=True, slots=True)
class LocalAccount:
    scope: AccountScope
    state: ProviderStateRecord = field(repr=False)
    oauth: CredentialRecord = field(repr=False)
    lease: CredentialRecord | None = field(repr=False)
    lease_binding: Mapping[str, object] | None = field(repr=False)


def renewal_due() -> int | None:
    """The account's generation when a sign-in is saved but its short access token has run out.

    The next turn renews it. Reading a model list never does.
    """
    try:
        profile, sdk = resolve_profile(), account.authority()
        oauth = sdk.read_tokens().get(account.PRODUCTION)
        if oauth is None or not oauth.refresh_token or oauth.expires_at > time.time():
            return None
        store = AccountGenerationStore(
            profile.state_dir, lock_target=sdk.token_path(), profile_name=profile.name,
        )
        return store.read(AuthProvider.SYNTH).account_generation
    except (AdapterError, AuthContractError, AuthorityRefused, OSError, ValueError):
        return None


def inspect_scope(provider: str) -> AccountScope | None:
    """Read the provider process's current account fence without network I/O."""
    local = read_local_account(provider)
    return local.scope if local is not None else None


def observe(provider: str, model: str) -> Observation:
    """Return only a fresh, exact-model denial for an unchanged credential scope."""
    local = read_local_account(provider)
    if local is None:
        return Observation()
    try:
        reason = _live_denial(local, model)
    except AdapterError as error:
        # Generic HTTP, network and mismatched-source failures establish no denial.
        reason = _explicit_denial(error.code, reason=error.reason_category)
    current = inspect_scope(provider)
    if current != local.scope:
        return Observation()
    if reason is None:
        return Observation(scope=current)
    return Observation(_Decision.DENIED, current, reason)


def _file_epoch(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def managed_route(provider: str) -> bool:
    """Whether `provider` runs on the signed-in Synth account, not an explicit key or grant."""
    if provider != INKLING or os.environ.get("SYNTH_API_KEY"):
        return False
    if any(beta_env(name) is not None for name in (
        "SYNTH_CODE_CUSTOMER_KEY",
        "SYNTH_CODE_INFERENCE_GRANT_FILE",
        "SYNTH_CODE_INFERENCE_SESSION",
    )):
        return False
    return beta_env("SYNTH_CODE_SHOAL_ORIGIN", enrollment.SHOAL) == enrollment.SHOAL


def read_local_account(provider: str) -> LocalAccount | None:
    if not managed_route(provider):
        return None
    try:
        if qualification_shoal_origin() is not None:
            return None
        return _read_oauth_account()
    except (AdapterError, AuthContractError, AuthorityRefused, OSError, ValueError):
        return None


def _read_oauth_account() -> LocalAccount | None:
    profile = resolve_profile()
    sdk = account.authority()
    path = sdk.token_path()
    if (
        profile.name != "production"
        or profile.isolated
        or profile.api_base != account.PRODUCTION
        or sdk.api_base != profile.api_base
        or sdk.oauth_base(profile.api_base) != sdk.DEFAULT_OAUTH_BASE_URL
        or path.resolve() != profile.synth_credential_file.resolve()
    ):
        return None
    store = AccountGenerationStore(
        profile.state_dir, lock_target=path, profile_name=profile.name,
    )
    state = store.read(AuthProvider.SYNTH)
    if state.profile_name != profile.name:
        return None
    epoch = _file_epoch(path)
    credentials = sdk.read_tokens()
    oauth = credentials.get(profile.api_base)
    now = time.time()
    if oauth is None or oauth.expires_at <= now or not oauth.access_token:
        return None
    lease, metadata = enrollment.stored_lease(credentials.get(enrollment.SHOAL))
    if lease is not None and lease.expires_at <= now:
        lease = None
    source = _Source.CORE_FREE_ELIGIBILITY
    binding = None
    if lease is not None:
        binding = metadata.get("binding")
        if not isinstance(binding, Mapping) or not lease.access_token:
            return None
        if binding.get("origin") != profile.api_base:
            return None
        if state.organization_id is not None and state.organization_id != binding.get("org_id"):
            return None
        source = _Source.SHOAL_SAVED_LEASE
    if epoch != _file_epoch(path) or state != store.read(AuthProvider.SYNTH):
        return None
    # File metadata and consent identify replacement without hashing or exposing credentials.
    version = json.dumps(
        [epoch, state.account_only_consent, state.revocation_state, state.organization_id],
        separators=(",", ":"),
    ).encode()
    scope = AccountScope(
        profile.name, state.account_generation, source, hashlib.sha256(version).hexdigest(),
    )
    return LocalAccount(scope, state, oauth, lease, binding)


def _explicit_denial(code: object, *, reason: object) -> ReasonCategory | None:
    base = AdapterCode.parse(code).base if isinstance(code, str) and code else ""
    if base in _SCOPE_MISMATCH_CODES:
        return None
    category, _ = classify_error(
        base if base in _EXPLICIT_DENIAL_CODES else "",
        reason_category=reason if isinstance(reason, str) else None,
    )
    return category if category in _DENIAL_REASONS else None


def _live_denial(local: LocalAccount, model: str) -> ReasonCategory | None:
    base, bearer = account.PRODUCTION, local.oauth.access_token
    binding = enrollment.verify_scoped_identity(base, bearer, typed_core_errors=True)
    if local.state.organization_id is not None and local.state.organization_id != binding["org_id"]:
        return None
    if local.lease is not None:
        if local.lease_binding != binding:
            return None
        payload, _ = api(
            enrollment.SHOAL + "/v1/models", local.lease.access_token, method="GET",
            typed_core_errors=True,
        )
        return _shoal_model_denial(payload, model)

    eligibility = enrollment.check_free_eligibility(base, bearer)
    if eligibility.get("eligible") is False:
        return _explicit_denial(eligibility.get("code"), reason=eligibility.get("reason_category"))
    allowed = eligibility.get("allowed_models")
    if eligibility.get("eligible") is True and isinstance(allowed, list) and model not in allowed:
        return ReasonCategory.UNAVAILABLE_MODEL
    return None


def _shoal_model_denial(payload: object, model: str) -> ReasonCategory | None:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("data"), list):
        return None
    matches = [row for row in payload["data"] if isinstance(row, Mapping) and row.get("id") == model]
    if len(matches) != 1:
        return None
    details = matches[0].get("shoal")
    if not isinstance(details, Mapping):
        return None
    availability = details.get("availability")
    state = availability.get("state") if isinstance(availability, Mapping) else None
    reason = _MODEL_REFUSALS.get(state) if isinstance(state, str) else None
    if reason is not None:
        return reason
    if details.get("qualified") is False:
        return ReasonCategory.UNAVAILABLE_MODEL
    return None


def main() -> int:
    """Read a bounded request and emit exactly one credential-free response."""
    try:
        raw = sys.stdin.buffer.read(_REQUEST_BYTES_MAX + 1)
        if len(raw) > _REQUEST_BYTES_MAX:
            return 2
        request = json.loads(raw)
        if not isinstance(request, dict) or set(request) != {"operation", "provider", "model"}:
            return 2
        operation, provider, model = request["operation"], request["provider"], request["model"]
        if (
            operation not in ("scope", "observe")
            or not isinstance(provider, str)
            or not isinstance(model, str)
            or not 0 < len(model) <= _MODEL_LENGTH_MAX
        ):
            return 2
        result = (
            Observation(scope=inspect_scope(provider))
            if operation == "scope" else observe(provider, model)
        )
    except Exception:  # noqa: BLE001 -- The subprocess wire maps all probe failures to unknown.
        # A probe failure must never supply a refusal or expose credential data.
        result = Observation()
    json.dump(asdict(result), sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
