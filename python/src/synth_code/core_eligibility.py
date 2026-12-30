"""Read-only refusal policy for a Core send bound to a runtime selection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .auth_session.schema import ProviderSnapshot

__all__ = [
    "CoreAccountScope",
    "CoreEligibility",
    "CoreSelection",
    "decide_core_eligibility",
    "projected_core_refusal",
    "runtime_core_refusal",
]


class CoreEligibility(StrEnum):
    """A refusal check. DEFER leaves admission to the existing runtime path."""

    DEFER = "defer"
    DENIED = "denied"
    STALE_SELECTION = "stale_selection"
    STALE_ACCOUNT = "stale_account"


@dataclass(frozen=True, slots=True)
class CoreAccountScope:
    """Account identity and source established by the caller for the selected route."""

    generation: int
    profile_name: str
    origin: str
    organization_id: str | None = None
    chatgpt_profile_source: str | None = None


@dataclass(frozen=True, slots=True)
class CoreSelection:
    """Selected Core route and revision from the runtime snapshot."""

    workspace: str
    run: str
    revision: str
    provider: str
    model: str | None
    effort: str | None = None
    service_tier: str | None = None
    account: CoreAccountScope | None = None


def decide_core_eligibility(
    expected: CoreSelection,
    current: CoreSelection,
    *,
    account_snapshot: ProviderSnapshot | None = None,
    observed_for: CoreSelection | None = None,
) -> CoreEligibility:
    """Recognize a matching denial without granting authority or performing I/O.

    The caller binds the account observation to the exact selection it checked.
    Missing or unbound observations, including inventory-only model data, leave
    admission to the existing path. A late observation cannot decide a different
    route or account. Callers must still fence replies from concurrent requests
    for the same selection.
    """
    if expected != current:
        return CoreEligibility.STALE_SELECTION

    account = current.account
    if account is None or account_snapshot is None or observed_for is None:
        return CoreEligibility.DEFER

    # Refusal labels on a saved conversation need no account client.
    from .auth_session.schema import AuthProvider, ReasonCategory

    provider = {
        "inkling-2-mini": AuthProvider.SYNTH,
        "chatgpt-subscription": AuthProvider.CHATGPT,
    }.get(current.provider)
    if provider is None:
        return CoreEligibility.DEFER

    observed_account = CoreAccountScope(
        generation=account_snapshot.account_generation,
        profile_name=account_snapshot.profile_name,
        origin=account_snapshot.origin,
        organization_id=account_snapshot.organization_id,
        chatgpt_profile_source=account_snapshot.chatgpt_profile_source,
    )
    if observed_for != current or account_snapshot.provider is not provider or observed_account != account:
        return CoreEligibility.STALE_ACCOUNT

    if (
        account_snapshot.account_only_consent
        or account_snapshot.allowance_state == "ineligible"
        or account_snapshot.reason_category in {
            ReasonCategory.ACCOUNT_ONLY_CONSENT,
            ReasonCategory.MISSING_SCOPE,
            ReasonCategory.REVOKED,
            ReasonCategory.SELECT_ELIGIBLE_ORG,
            ReasonCategory.UNAVAILABLE_MODEL,
            ReasonCategory.VERIFY_EMAIL,
            ReasonCategory.WAIT_FOR_RESET,
        }
    ):
        return CoreEligibility.DENIED

    return CoreEligibility.DEFER


def _dispatch_refusal_label(check: str) -> str | None:
    """Label the runtime's explicit Core model refusal checks."""
    if check == "model_dispatch_authorized":
        return "Not available to this account"
    if check == "model_not_shut_down":
        return "Model shut down"
    return None


def projected_core_refusal(target: Mapping[str, object]) -> tuple[str, str] | None:
    """Read the refusal carried by the exact selected target in the runtime snapshot."""
    code = target.get("dispatch_refusal")
    if target.get("role") != "core" or not isinstance(code, str):
        return None
    label = _dispatch_refusal_label(code)
    return (code, label) if label is not None else None


def runtime_core_refusal(refusal: object) -> tuple[str, str] | None:
    """Recognize the same refusal on the runtime's submit result."""
    if not isinstance(refusal, Mapping) or refusal.get("code") != "invalid_provider_model":
        return None
    if refusal.get("retryable") is not False:
        return None
    check = refusal.get("failed_check")
    if not isinstance(check, str):
        return None
    label = _dispatch_refusal_label(check)
    return (check, label) if label is not None else None
