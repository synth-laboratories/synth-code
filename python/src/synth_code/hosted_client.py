"""The customer-scoped Synth SDK client shared by hosted surfaces (artifacts, Swarms, receipts).

Split from ``services.py`` (SYN-6284) so the public edition can ship hosted artifacts without
the Swarms surface. Fixture and key overrides are beta-only switches (``edition.beta_env``):
the public build always talks to the signed-in production origin.
"""

from __future__ import annotations

from enum import StrEnum
from urllib.parse import urlsplit

from synth_ai import SynthClient
from synth_ai.errors import SynthError

from .edition import beta_env
from .limits import LIMITS
from .sdk_sign_in import sdk_http_client
from .synth_authority import AuthorityRefused, SynthAuthority

PRODUCTION_ORIGIN = "https://api.usesynth.ai"
FIXTURE_TOKEN = "fixture-only"


class HostedRoute(StrEnum):
    SIGNED_IN = "signed_in"
    FIXTURE = "fixture"
    STAGING = "staging"


class HostedBindingInvalid(ValueError):
    """The requested origin and credential pair is not one this build may use."""

    code = "hosted_binding_invalid"
    service = "synth_hosted"
    stage = "client_binding"

    def __init__(self, cause: str) -> None:
        self.cause = cause
        super().__init__(f"{self.code}: {cause}")


def hosted_route() -> HostedRoute:
    """The route this process binds; every non-default route is a beta-only switch."""
    if beta_env("SYNTH_CODE_FIXTURE") == "1":
        return HostedRoute.FIXTURE
    requested = beta_env("SYNTH_CODE_HOSTED_ROUTE")
    if requested is None:
        return HostedRoute.SIGNED_IN
    if requested != HostedRoute.STAGING.value:
        raise HostedBindingInvalid(f"unknown hosted route {requested!r}")
    return HostedRoute.STAGING


def customer() -> SynthClient:
    token = beta_env("SYNTH_CODE_CUSTOMER_KEY")
    route = hosted_route()
    if route is HostedRoute.FIXTURE:
        origin = beta_env("SYNTH_CODE_SWARMS_FIXTURE_ORIGIN")
        url = urlsplit(origin or "")
        if url.hostname != "127.0.0.1" or url.scheme != "http" or token != FIXTURE_TOKEN:
            raise HostedBindingInvalid("fixture origin must be loopback http with the fixture token")
    elif route is HostedRoute.STAGING:
        # The staging Core origin is named by the beta-only SDK origin switch, so no
        # internal host ships in the public export (scripts/dev_staging.py CORE_ORIGIN).
        origin = beta_env("SYNTH_API_BASE_URL")
        if not token:
            raise HostedBindingInvalid("the staging route needs the staging automation key")
        if origin is None or urlsplit(origin).scheme != "https" or origin == PRODUCTION_ORIGIN:
            raise HostedBindingInvalid("the staging route needs an https non-production SYNTH_API_BASE_URL")
    elif token:
        origin = SynthAuthority.for_build().api_base
        if origin != PRODUCTION_ORIGIN:
            raise HostedBindingInvalid("a customer key is bound to the production Synth origin")
    else:
        # Let the same credential lock own refreshes for hosted and inference callers.
        try:
            origin, token = SynthAuthority.for_build().credentials()
        except AuthorityRefused as error:
            raise SynthError(f"Synth sign-in unavailable: {error.code.value}") from error
        if not token:
            raise SynthError("Set SYNTH_API_KEY or run synth login")
    return SynthClient(
        api_key=token,
        base_url=origin,
        timeout=LIMITS.synth_client_timeout_seconds,
        retries=0,
        http_client=sdk_http_client(token, timeout=LIMITS.synth_client_timeout_seconds),
    )
