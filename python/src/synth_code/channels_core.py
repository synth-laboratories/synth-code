"""Ask Core whether the signed-in organization has a Synth admin's approval for an Alpha feature.

The contract is ``docs/engine-v2/ALPHA_ACCESS_CONTRACT.md``. This side only reads the answer and
files a request; no code here can grant anything.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from .account import account_receipt, customer
from .account_check import sign_in_undecided
from .account_http import CREDENTIAL_UNAVAILABLE, AdapterError, api
from .channels import (
    SCHEMA,
    Access,
    AccessCause,
    AccessState,
    Feature,
    decode_access,
    utc_now,
)
from .client import Client

__all__ = ["CoreAccess", "reader_for"]

_PATH = "/v1/alpha-access/"


def _failed(error: AdapterError) -> AccessCause:
    status = error.kind.status
    if sign_in_undecided(error.kind):
        return AccessCause.UNREACHABLE
    if status == 401 or error.kind.base in ("customer_grant_required", CREDENTIAL_UNAVAILABLE):
        return AccessCause.SIGNED_OUT
    if status == 404:
        return AccessCause.NOT_OFFERED
    return AccessCause.UNREACHABLE if status is None or status >= 500 else AccessCause.REFUSED


@dataclass(frozen=True, slots=True)
class CoreAccess:
    """The caller's credential goes to the Core it was issued for, and nowhere else."""

    credential: Callable[[], tuple[str, str]] = customer
    organization: Callable[[str, str], Mapping[str, object]] = account_receipt
    now: Callable[[], datetime] = utc_now

    def read(self, feature: Feature) -> Access:
        return self._ask(feature, request=False)

    def request(self, feature: Feature) -> Access:
        """File one request. Core keeps one pending request an organization and feature, so a resend is safe."""
        return self._ask(feature, request=True)

    def _ask(self, feature: Feature, *, request: bool) -> Access:
        try:
            base, token = self.credential()
            organization = self.organization(base, token).get("org_id")
            if not isinstance(organization, str):
                return Access(AccessState.UNVERIFIED, AccessCause.REPLY_INVALID)
            url = f"{base}{_PATH}{feature.id}"
            if request:
                key = hashlib.sha256(f"{SCHEMA}\n{organization}\n{feature.id}".encode()).hexdigest()
                try:
                    api(url + "/requests", token, payload={"schema": SCHEMA}, key=key)
                except AdapterError as error:
                    if not error.uncertain:
                        raise
                # The answer to a request, lost or not, is what Core says afterwards.
            body, _ = api(url, token)
        except AdapterError as error:
            return Access(AccessState.UNVERIFIED, _failed(error))
        except ValueError:
            return Access(AccessState.UNVERIFIED, AccessCause.REPLY_INVALID)
        return decode_access(body, feature, organization, self.now())


def reader_for(client: object) -> CoreAccess | None:
    """Core is asked only for an owner connected to a real runtime; a viewer or a stand-in sees "not checked"."""
    return CoreAccess() if isinstance(client, Client) and client.viewer is None else None
