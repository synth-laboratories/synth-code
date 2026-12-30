"""The signed-in account's model list, for the runtime's `model/list` refresh (SUB-614).

The runtime starts this as a provider process: one JSON request on stdin, one JSON reply on
stdout. It reads with the saved session only. It never signs in, renews or spends.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING
from urllib import request as http

from . import account, codex_sub, company_blocks, enrollment, on_device, project_rules
from .account_http import AdapterError, FreeUsageRefusal, api
from .agent_accounts import AgentAccount, key_accounts
from .auth_session.schema import ReasonCategory
from .core_eligibility_probe import LocalAccount, managed_route, read_local_account, renewal_due
from .limits import LIMITS
from .model_catalog_schema import AvailabilityReason, FundingSource
from .model_list_rows import InvalidList, Listed, chatgpt_rows, eligibility_rows, openai_rows, synth_rows
from .shoal import ShoalError

if TYPE_CHECKING:
    from .notebook_agent_keys import AgentKey

__all__ = ["CHATGPT_MODELS_URL", "SOURCES", "ChatGpt", "KeyAccount", "OnDevice", "Refusal", "Refused", "Source", "Synth", "discover", "main"]

_SPENT_CODES = (FreeUsageRefusal.ALLOWANCE_EXHAUSTED, "shoal_allowance_exhausted")
_REQUEST_BYTES_MAX = LIMITS.model_discovery_request_bytes_max
# https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference
CHATGPT_MODELS_URL = "https://api.openai.com/v1/models"


class Refusal(StrEnum):
    """Why there is no fresh list. The runtime's `ListFault` has the same names."""

    SIGNED_OUT = "signed_out"
    NOT_ELIGIBLE = "not_eligible"
    ALLOWANCE_EXHAUSTED = "allowance_exhausted"
    # Signed in, and the short access token has run out. The next turn renews it.
    RENEWAL_DUE = "renewal_due"
    # An explicit key or grant is in use, and nothing here has checked its list.
    UNVERIFIED_ROUTE = "unverified_route"
    ACCOUNT_CHANGED = "account_changed"
    UNREACHABLE = "unreachable"
    INVALID_LIST = "invalid_list"


class Refused(Exception):
    def __init__(self, reason: Refusal, account_key: str | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.account_key = account_key


class _NoModels(Exception):
    """The provider answered that this account may use none."""

    def __init__(self, reason: Refusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Session:
    """The signed-in account. `key` stays the same while tokens are renewed; `fence` does not."""

    key: str
    fence: object


def _key(*identity: object) -> str:
    """An opaque name for an account: nothing about the account can be read back from it."""
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _waiting_org_id() -> str | None:
    try:
        from .auth_session.locking import AccountGenerationStore
        from .auth_session.profiles import resolve_profile
        from .auth_session.schema import AuthProvider

        profile = resolve_profile()
        store = AccountGenerationStore(
            profile.state_dir, lock_target=profile.synth_credential_file, profile_name=profile.name,
        )
        return store.read(AuthProvider.SYNTH).organization_id
    except Exception:  # noqa: BLE001 - best-effort cache fence alignment
        return None


def _synth_account_key(generation: int, org_id: str | None) -> str:
    if isinstance(org_id, str) and org_id:
        return _key("synth", generation, org_id)
    return _key("synth", generation)


class Synth:
    def __init__(
        self, local: Callable[[str], LocalAccount | None] = read_local_account,
        call: Callable[..., object] = api, waiting: Callable[[], int | None] = renewal_due,
    ) -> None:
        self._local, self._call, self._waiting = local, call, waiting
        self._provider = codex_sub.shoal.STEP_MODEL
        self._account: LocalAccount | None = None

    def session(self) -> Session | None:
        if not managed_route(self._provider):
            raise Refused(Refusal.UNVERIFIED_ROUTE)
        self._account = found = self._local(self._provider)
        if found is None:
            if (generation := self._waiting()) is not None:
                org_id = _waiting_org_id() if self._waiting is renewal_due else None
                raise Refused(Refusal.RENEWAL_DUE, _synth_account_key(generation, org_id))
            return None
        org_id: str | None = None
        if found.state is not None:
            org_id = found.state.organization_id
            if not org_id and isinstance(found.lease_binding, Mapping):
                raw_org = found.lease_binding.get("org_id")
                org_id = raw_org if isinstance(raw_org, str) and raw_org else None
        return Session(_synth_account_key(found.scope.account_generation, org_id), found.scope)

    def read(self) -> tuple[Listed, ...]:
        found = self._account
        if found is None:
            raise Refused(Refusal.SIGNED_OUT)
        if found.lease is None:
            facts = enrollment.check_free_eligibility(account.PRODUCTION, found.oauth.access_token, query=self._call)
            allowed = facts.get("allowed_models")
            if facts["eligible"] is not True:
                spent = facts["reason_category"] == ReasonCategory.WAIT_FOR_RESET or facts["code"] in _SPENT_CODES
                raise _NoModels(Refusal.ALLOWANCE_EXHAUSTED if spent else Refusal.NOT_ELIGIBLE)
            if not allowed:
                raise InvalidList("no allowed models")
            return eligibility_rows(allowed)
        _, terms = enrollment.stored_lease(found.lease)
        funding = FundingSource.SYNTH_FREE if enrollment.is_server_free(terms) else FundingSource.UNKNOWN
        payload, _ = self._call(
            enrollment.SHOAL + "/v1/models", found.lease.access_token, method="GET", typed_core_errors=True,
        )
        return synth_rows(payload, funding)


class ChatGpt:
    def __init__(
        self, auth: Callable[[], codex_sub.CodexAuth] = codex_sub.read_auth, call: Callable[..., object] = api,
    ) -> None:
        self._auth, self._call = auth, call
        self._token = ""

    def session(self) -> Session | None:
        try:
            found = self._auth()
        except ShoalError:
            return None  # Both codes mean that no usable sign-in is saved.
        self._token = found.access_token
        key = _key("chatgpt", codex_sub.account_fingerprint("models", found))
        return Session(key, key)

    def read(self) -> tuple[Listed, ...]:
        try:
            payload, _ = self._call(CHATGPT_MODELS_URL, self._token, method="GET")
        except AdapterError as error:
            if error.kind.status == 401:
                raise _NoModels(Refusal.SIGNED_OUT) from error
            if error.kind.status == 403:
                # A valid subscription can answer turns while not authorizing a live model list.
                # Preserve the signed-in account fence for any same-account cached results.
                raise _NoModels(Refusal.UNVERIFIED_ROUTE) from error
            raise
        return chatgpt_rows(payload)


class KeyAccount:
    """An account that a stored key opens. Another key has a list of its own."""

    def __init__(
        self, account: AgentAccount, key: Callable[[AgentAccount], AgentKey] | None = None,
        call: Callable[..., object] = api,
    ) -> None:
        self._account, self._key, self._call = account, key, call
        self._secret = ""

    def session(self) -> Session | None:
        from .notebook_agent_keys import AgentKeyRefused, agent_key

        try:
            found = (self._key or agent_key)(self._account)
        except AgentKeyRefused:
            return None
        self._secret = found.secret
        key = _key(self._account.key, found.digest)
        return Session(key, key)

    def read(self) -> tuple[Listed, ...]:
        try:
            payload, _ = self._call(f"{self._account.origin}/models", self._secret, method="GET")
        except AdapterError as error:
            if error.kind.status == 401:
                raise _NoModels(Refusal.SIGNED_OUT) from error
            raise
        listed = openai_rows(payload, self._account.models.models)
        if not listed:
            raise _NoModels(Refusal.NOT_ELIGIBLE)
        return listed


class OnDevice:
    """The engine on this machine. Only the models Synth Code knows are offered: an engine also lists its helpers."""

    def __init__(self, origin: str = on_device.ORIGIN, on: Callable[[], bool] = on_device.is_on,
                 via: http.OpenerDirector | None = None) -> None:
        self._origin, self._on, self._via = origin, on, via or on_device.opener()

    def session(self) -> Session | None:
        key = _key(on_device.KEY, self._origin)
        return Session(key, key) if self._on() else None

    def read(self) -> tuple[Listed, ...]:
        try:
            with self._via.open(f"{self._origin}/models", timeout=LIMITS.on_device_list_timeout_seconds) as answer:
                payload = json.loads(answer.read(LIMITS.account_http_response_bytes_max))
        except (OSError, HTTPException) as error:
            raise AdapterError("on_device_unreachable", uncertain=False) from error
        except ValueError as error:
            raise InvalidList("not JSON") from error
        rows = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(rows, list):
            raise InvalidList("no model rows")
        found = {row.get("id"): row.get("max_model_len") for row in rows if isinstance(row, Mapping)}
        listed = tuple(
            Listed(id=model, availability=AvailabilityReason.AVAILABLE, funding=FundingSource.LOCAL,
                   context_tokens=size if type(size := found[model]) is int and size > 0 else None)
            for model in on_device.MODELS if model in found
        )
        if not listed:
            raise InvalidList("no model that Synth Code knows")
        return listed


Source = Synth | ChatGpt | KeyAccount | OnDevice
SOURCES: Mapping[str, Callable[[], Source]] = {
    codex_sub.shoal.STEP_MODEL: Synth,
    codex_sub.PROVIDER_ID: ChatGpt,
    **{account.provider: partial(KeyAccount, account) for account in key_accounts()},
    on_device.PROVIDER_ID: OnDevice,
}


def _source_companies(source: Source) -> tuple[tuple[str, str], ...]:
    if isinstance(source, Synth):
        return (("synth", "Synth"),)
    if isinstance(source, ChatGpt):
        return company_blocks.companies_at(CHATGPT_MODELS_URL)
    if isinstance(source, KeyAccount):
        return company_blocks.companies_at(source._account.origin)
    return ()


def _blocked(source: Source, workspace: Path | None = None) -> bool:
    companies = _source_companies(source)
    if not companies:
        return False
    try:
        if company_blocks.reason(companies) is not None:
            return True
        if workspace is not None:
            rules = project_rules.rules_of(workspace)
            if rules.label is project_rules.Label.SECRET:
                return True
            if any(company in rules.stopped for company, _ in companies):
                return True
    except project_rules.RulesUnreadable:
        return True
    return False


def discover(source: Source, *, workspace: Path | None = None) -> tuple[str, tuple[Listed, ...]]:
    """The account's key and every model its provider lists for it."""
    if _blocked(source, workspace):
        raise Refused(Refusal.UNVERIFIED_ROUTE)
    before = source.session()
    if before is None:
        raise Refused(Refusal.SIGNED_OUT)

    def current_key() -> str:
        # A refusal can unlock a cached list, so it needs the same check as a fresh reply.
        after = source.session()
        if after is None or after.fence != before.fence:
            raise Refused(Refusal.ACCOUNT_CHANGED)
        return before.key

    try:
        listed = source.read()
    except AdapterError as error:
        raise Refused(Refusal.UNREACHABLE, current_key()) from error
    except _NoModels as answer:
        raise Refused(answer.reason, current_key()) from answer
    except InvalidList as error:
        raise Refused(Refusal.INVALID_LIST, current_key()) from error
    return current_key(), listed


def main(sources: Mapping[str, Callable[[], Source]] = SOURCES) -> int:
    raw = sys.stdin.buffer.read(_REQUEST_BYTES_MAX + 1)
    request = json.loads(raw) if len(raw) <= _REQUEST_BYTES_MAX else None
    if not isinstance(request, Mapping) or set(request) != {"provider"} or request["provider"] not in sources:
        return 2
    try:
        key, listed = discover(sources[request["provider"]](), workspace=Path.cwd())
        reply: dict[str, object] = {"kind": "listed", "account": key, "models": [model.to_wire() for model in listed]}
    except Refused as refused:
        reply = {"kind": "refused", "reason": refused.reason.value, "account": refused.account_key}
    json.dump(reply, sys.stdout, separators=(",", ":"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
