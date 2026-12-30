"""Read displayable subscription facts on demand, without starting model turns."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING

from .agent_accounts import (
    ACCOUNTS,
    CHATGPT,
    PROVIDER_BINDINGS,
    PROVIDER_ROUTES,
    REFLECTION,
    SYNTH,
    AgentAccount,
    Connection,
    by_key,
    by_provider,
    route_by_key,
)
from .edition import beta_env
from .fault_words import why
from .limits import LIMITS
from .sign_in_token import person_asks

if TYPE_CHECKING:
    from .account_http import AdapterError

INKLING = SYNTH.provider
SERVICE_TIERS = ("standard", "fast", "ultrafast")


def _account():
    mod = globals().get("account")
    if mod is None:
        from . import account as mod

        globals()["account"] = mod
    return mod


def __getattr__(name: str):
    if name == "account":
        return _account()
    if name in ("SERVICE_HTTP", "AdapterCode", "AdapterError", "api"):
        from . import account_http

        value = getattr(account_http, name)
        globals()[name] = value
        return value
    if name == "AccountCheck":
        from .account_check import AccountCheck

        globals()[name] = AccountCheck
        return AccountCheck
    if name == "EXPIRED_SESSION_CODES":
        from .shoal import EXPIRED_SESSION_CODES

        globals()[name] = EXPIRED_SESSION_CODES
        return EXPIRED_SESSION_CODES
    if name in ("INKLING_RETENTION", "privacy"):
        from . import model_privacy

        value = getattr(model_privacy, name)
        globals()[name] = value
        return value
    if name == "built_in_details":
        from .model_list_view import built_in_details

        globals()[name] = built_in_details
        return built_in_details
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def synth_model_details(model):
    """Picker details for a Synth model; Free-plan models carry their retention line."""
    from .model_privacy import privacy

    entry = privacy(model)
    if entry is None:
        return {"label": model}
    return {"label": entry.label, "privacy": entry.lines}


def service_tiers(model):
    advertised = {
        tier["name"].lower(): tier["id"] for tier in model.get("serviceTiers", [])
    }
    # App-server supports explicit default speed even when the catalog only lists upgrades.
    advertised.setdefault("standard", "default")
    return {name: advertised[name] for name in SERVICE_TIERS if name in advertised}


def tier_label(tier, details):
    if tier is None:
        return details.get("tier")
    return next(
        (
            name
            for name, identity in details.get("service_tiers", {}).items()
            if identity == tier
        ),
        {"default": "standard", "priority": "fast"}.get(tier, tier),
    )


def preview_tier(tier, details):
    label = tier_label(tier, details)
    return None if label in ("standard", "default", "auto") else label


def available_models(provider, workspace=None):
    if provider == INKLING:
        return {
            provider: synth_model_details(provider)
            | {"tier": "standard", "service_tiers": {"standard": "default"}}
        }
    if provider == CHATGPT.provider:
        from . import codex_sub

        return {
            model: {
                "tier": "standard",
                "efforts": list(spec.efforts),
                "default": spec.default_effort,
                "max_output_tokens": spec.max_output_tokens,
                "wire_max_output_tokens": spec.wire_max_output_tokens,
                "service_tiers": {"standard": "default"},
            }
            for model, spec in codex_sub.MODEL_CATALOG.items()
        }
    if (found := by_provider(provider)) is not None and found.connection is Connection.API_KEY:
        from .model_list_view import built_in_details

        return built_in_details(found.models)
    if provider == "reflection-subscription":
        from . import reflection_sub

        return {
            model: {
                "tier": "standard",
                "efforts": list(spec.efforts),
                "default": spec.default_effort,
                "max_output_tokens": spec.max_output_tokens,
                "service_tiers": {"standard": "default"},
            }
            for model, spec in reflection_sub.MODEL_CATALOG.items()
        }
    if provider == "on-device":
        from . import on_device

        return {
            model: {
                "tier": "standard",
                "efforts": [],
                "default": None,
                "max_output_tokens": LIMITS.step_output_tokens,
                "service_tiers": {"standard": "default"},
            }
            for model in on_device.MODELS
        }
    raise ValueError("This provider does not expose selectable models")


def selectable_models(provider, workspace=None, supported_model_ids=None):
    """Intersect the owner target's supported models with the verified lease's catalog."""
    if provider != INKLING and supported_model_ids is not None:
        if not isinstance(supported_model_ids, list):
            raise ValueError("Runtime catalog unavailable")
        return {k: v for k, v in available_models(provider, workspace).items()
                if k in supported_model_ids}
    if provider != INKLING or supported_model_ids is None:
        return available_models(provider, workspace)
    if not isinstance(supported_model_ids, list) or any(
        not isinstance(model, str) or not model for model in supported_model_ids
    ):
        raise ValueError("Synth Code could not verify which models this runtime supports.")
    from . import enrollment, lease_renewal

    def read_catalog():
        return enrollment.active(include_model_catalog=True)

    from .account_http import AdapterError
    from .shoal import EXPIRED_SESSION_CODES

    try:
        # A catalog read may refresh an existing Free session. It must never
        # authorize a new grant, renew a paid reservation or change providers.
        _, lease = lease_renewal.session_renewer().credential(read_catalog, renew_free_only=True)
    except lease_renewal.LeaseRenewalFailed as error:
        reason = {"sign_in": "Synth sign-in required", "allowance": "Synth allowance exhausted"}
        raise ValueError(reason.get(error.reason, "Synth renewal unavailable")) from error
    except AdapterError as error:
        if error.kind.base in ("shoal_inference_grant_required", *EXPIRED_SESSION_CODES):
            raise ValueError("Synth sign-in required") from error
        raise ValueError("Synth model catalog unavailable") from error
    eligible = frozenset(lease["eligible_model_ids"])
    return {
        model: synth_model_details(model)
        | {"tier": "standard", "service_tiers": {"standard": "default"}}
        for model in supported_model_ids
        if model in eligible
    }


@dataclass(frozen=True, slots=True)
class AccountStatus:
    state: str
    details: tuple[tuple[str, str], ...]


class AccountCheckFault(StrEnum):
    """Why an account check produced no facts."""

    AUTHORITY_REFUSED = "account_authority_refused"
    CREDENTIAL_IO = "account_credential_io"
    CANCELED = "account_check_canceled"
    RAISED = "account_check_raised"


@dataclass(frozen=True, slots=True)
class AccountUnavailable:
    """A failed account check, rendered in its picker row instead of raised into the loop."""

    fault: AccountCheckFault
    cause: str


def _state(state: str) -> AccountStatus:
    return AccountStatus(state, ())


def _unread(error: AdapterError) -> str:
    from .account_check import AccountCheck
    from .account_http import SERVICE_HTTP, AdapterCode

    if error.kind == AdapterCode(SERVICE_HTTP, status=401):
        return "Sign-in expired"
    return "Account unavailable" if AccountCheck.of(error.kind).sign_in_holds else "Sign in again"


@person_asks()
def synth() -> AccountStatus:
    from .account_http import AdapterError

    acct = _account()
    try:
        if (
            not beta_env("SYNTH_CODE_CUSTOMER_KEY")
            and not acct.authority().status().authenticated
        ):
            return _state("Signed out")
        base, token = acct.customer()
        receipt = acct.account_receipt(base, token)
    except ImportError:
        return _state("Synth SDK unavailable")
    except AdapterError as exc:
        return _state(_unread(exc))
    principal = receipt["principal"]
    details = (
        ("Email", principal.get("email")),
        ("User", principal.get("user_id")),
        ("Organization", receipt.get("organization")),
        ("Plan", receipt["plan"]),
        ("Allowance", allowance(base, token, receipt.get("org_id")).render()),
    )
    return AccountStatus(
        "Connected", tuple((label, value) for label, value in details if value)
    )


class AllowanceRefusal(StrEnum):
    FETCH_FAILED = "allowance_fetch_failed"
    ORG_MISMATCH = "allowance_org_mismatch"
    MALFORMED = "allowance_malformed"


ALLOWANCE_WORDS: Mapping[AllowanceRefusal, str] = MappingProxyType({
    AllowanceRefusal.FETCH_FAILED: "no answer from Synth",
    AllowanceRefusal.ORG_MISMATCH: "it belongs to another organization",
    AllowanceRefusal.MALFORMED: "answer not readable",
})


@dataclass(frozen=True, slots=True)
class Allowance:
    remaining: Decimal
    limit: Decimal
    reset_at: str

    def render(self) -> str:
        return f"${self.remaining:.2f} / ${self.limit:.2f} left · resets {self.reset_at}"


@dataclass(frozen=True, slots=True)
class NoIncludedAllowance:
    def render(self) -> str:
        return "None included"


@dataclass(frozen=True, slots=True)
class AllowanceUnavailable:
    code: AllowanceRefusal
    stage: str
    cause: str

    def render(self) -> str:
        return f"Unavailable · {ALLOWANCE_WORDS[self.code]}"


def allowance(base, token, organization) -> Allowance | NoIncludedAllowance | AllowanceUnavailable:
    """Included allowance from the billing balance, verified against the signed-in org."""
    from .account_http import AdapterError, api
    from .enrollment import money, seconds

    api_fn = globals().get("api") or api
    try:
        funding, _ = api_fn(base + "/v1/billing/balance", token)
    except AdapterError as exc:
        return AllowanceUnavailable(AllowanceRefusal.FETCH_FAILED, "billing.balance", exc.code)
    try:
        if funding["org_id"] != organization:
            return AllowanceUnavailable(
                AllowanceRefusal.ORG_MISMATCH, "billing.balance.org_id", "balance belongs to another organization"
            )
        included = funding["included_allowance"]
        if included is None:
            return NoIncludedAllowance()
        remaining = money(included["remaining"]) / 1000000
        limit = money(included["limit"]) / 1000000
        reset = included["reset_at"]
        seconds(reset)
    except AdapterError as exc:
        return AllowanceUnavailable(AllowanceRefusal.MALFORMED, "billing.balance.included_allowance", exc.code)
    except (KeyError, TypeError, ValueError) as exc:
        return AllowanceUnavailable(
            AllowanceRefusal.MALFORMED, "billing.balance.included_allowance", why(exc)
        )
    return Allowance(remaining, limit, reset)


@dataclass(frozen=True)
class SlotStatus:
    state: str
    principal: str | None
    model: str | None
    reason: str | None = None


def codex(*, probe_usage: bool = False) -> AccountStatus:
    """Displayable ChatGPT / Codex subscription status; network only with ``probe_usage``."""
    from . import codex_sub

    return codex_sub.status(probe_usage=probe_usage)


CONNECTED = "Connected"
KEY_SAVED = "Off for agents"  # a key is stored, and agents may not use it
_KEY_STATES = {"on": CONNECTED, "off": KEY_SAVED, "no_key": "No key", "disabled": "Disabled",
               "other_address": "Key for another address",
               "unknown_address": "Key for an unknown address", "unreadable": "Key unreadable",
               "permission_unreadable": "Permission unreadable"}


def key_account(found: AgentAccount) -> AccountStatus:
    """The state of an account that a stored key opens. Reads files only."""
    from .notebook_agent_keys import AgentUse, agent_use, found_in

    use = agent_use(found)
    return _state(f"Key found in {found_in(found)}" if use is AgentUse.ELSEWHERE else _KEY_STATES[use])


def _check(found: AgentAccount, *, probe_usage: bool = False) -> AccountStatus:
    match found.connection:
        case Connection.SYNTH_SIGN_IN:
            return synth()
        case Connection.CHATGPT_SIGN_IN:
            return codex(probe_usage=probe_usage)
        case Connection.API_KEY:
            return key_account(found)


def _account_line(found: AgentAccount) -> str:
    state = _check(found).state
    return f"{found.terminal_label} · {state}"


def _format_synth_login_result(result: dict) -> str:
    account_state = result.get("account_state")
    if account_state != "verified":
        from .account_check import signed_in_unchecked_line
        from .account_http import AdapterCode

        return signed_in_unchecked_line(AdapterCode.parse(str(account_state)), login="/login synth")
    grant = result.get("inference_grant")
    if grant in ("verified", "configured_unverified"):
        return "Synth account verified · Inkling active"
    return f"Synth account verified · {_account().inference_login_hint(grant or 'unreported')}"


def synth_login_options(device: bool, *, renew: bool | None = None) -> dict:
    """``account.lifecycle("login")`` options for ``/login synth``.

    Reuses a valid eligible lease instead of forcing ``renew=True`` unless explicit
    renewal is requested, preserving any pending idempotent ``request_id`` across
    uncertain failures.
    """
    if renew is None:
        from . import enrollment

        effective_renew = not enrollment.has_valid_eligible_free_lease()
    else:
        effective_renew = bool(renew)
    return {"device": device, "account_only": False, "renew": effective_renew}


def _run_synth_login(device: bool, *, renew: bool | None = None) -> str:
    if beta_env("SYNTH_CODE_CUSTOMER_KEY"):
        return "Synth uses SYNTH_CODE_CUSTOMER_KEY · update or unset it to change accounts"
    result = _account().lifecycle("login", **synth_login_options(device, renew=renew))
    return _format_synth_login_result(result)


def synth_login(action="synth", *, _login_fn=None, _browser_available=None):
    """Run Synth (with Inkling lease enrollment), Codex, or MCP server sign-in, or report status."""
    if action == "mcp" or action.startswith("mcp "):
        return _mcp_login(action.removeprefix("mcp").strip())
    if action in ("local", "local off"):
        from . import on_device

        enabled = on_device.switch(action == "local")
        if enabled:
            on_device.ensure_engine_started()
        return f"{on_device.LABEL} · {'On' if enabled else 'Off'}"
    name, _, rest = action.partition(" ")
    keyed = by_key(name)
    if keyed is not None and keyed.connection is Connection.API_KEY and rest in ("", "off"):
        return _key_login(keyed, off=rest == "off")
    if action not in ("", "status", "synth", "synth device", "synth renew", "synth device renew", "codex"):
        named = "|".join(found.key if found.connection is not Connection.API_KEY else f"{found.key} [off]"
                         for found in ACCOUNTS if found is not SYNTH)
        raise ValueError(f"Usage: /login [synth|synth device|{named}|local [off]|mcp ID]")
    if action in ("", "status"):
        return " | ".join(_account_line(found) for found in ACCOUNTS)
    if action == "codex":
        from . import codex_sub

        return codex_sub.login()
    from . import oauth

    explicit_renew = action in ("synth renew", "synth device renew")
    use_device = (
        True
        if action in ("synth device", "synth device renew")
        else not (_browser_available or oauth.browser_available)()
    )
    runner = _login_fn or (
        (lambda dev: _run_synth_login(dev, renew=True)) if explicit_renew else _run_synth_login
    )
    from .account_http import AdapterError
    from .lent_terminal import lent_terminal

    try:
        with lent_terminal():
            return runner(use_device)
    except ImportError:
        return "Install synth-code[synth] to sign in"
    except oauth.SignInTimedOut as error:
        return f"{error} Run /login synth to try again."
    except (RuntimeError, AdapterError) as error:
        if ended := oauth.stop_words(str(error).rpartition(": ")[2]):
            return f"{ended} Run /login synth to try again."
        return "Synth sign-in could not finish. Check your connection and run /login synth again."
    except KeyboardInterrupt:
        return "Synth sign-in canceled"


def _key_login(found: AgentAccount, *, off: bool) -> str:
    """The person's own act at the terminal: the key is typed there, never an argument and never shown."""
    import sys
    from getpass import getpass

    from . import notebook_agent_keys as keys
    from .lent_terminal import lent_terminal

    if off:
        ended = keys.granted_in(found.key)
        keys.switch_off(found)
        return " · ".join((_account_line(found), *ended))
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError(f"{found.label} needs a terminal")
    match keys.agent_use(found):
        case keys.AgentUse.ON | keys.AgentUse.OFF | keys.AgentUse.PERMISSION_UNREADABLE:
            kept = " [saved]"
        case keys.AgentUse.ELSEWHERE:
            kept = f" [found in {keys.found_in(found)}]"
        case _:
            kept = ""
    try:
        with lent_terminal():
            typed = getpass(f"{found.label} API key{kept}: ").strip()
    except (EOFError, KeyboardInterrupt):
        return f"{found.label} sign-in canceled"
    if not typed and not kept:
        return f"{found.label} sign-in canceled"
    keys.connect(found, typed or None)
    return _account_line(found)


def _mcp_login(server_id):
    """`/login mcp ID`: the `/mcp` picker's sign-in (SYN-6466). MCP servers are not model
    providers, so they have no ``OPTIONS`` row: that table binds providers to roles."""
    from .edition import EditionUnavailable, Feature, require_feature

    if not server_id:
        raise ValueError("Usage: /login mcp ID (/mcp lists your servers)")
    try:
        require_feature(Feature.MCP)
    except EditionUnavailable as error:
        raise ValueError(str(error)) from error
    from . import terminal_mcp
    return terminal_mcp.login(server_id, terminal_mcp.ModuleHost())


# Each check takes ``selected``: whether the active profile binds that provider to a role.
# A provider the profile has not selected is checked from local state only (no network).
OPTIONS = tuple(
    (found.terminal_label, found.key, lambda selected, found=found: _check(found, probe_usage=selected))
    for found in ACCOUNTS
)


DEFAULT_SIDE_PROVIDER = SYNTH.provider
DEFAULT_PROVIDER_ORDER = tuple(PROVIDER_BINDINGS.values())
PROVIDER_LOGIN_COMMANDS = {
    **{found.provider: "/login synth or synth-code login" if found is SYNTH else f"/login {found.key}" for found in ACCOUNTS},
    REFLECTION.provider: "Configure Reflection API key in Providers",
    "on-device": "/login local",
}
BINDINGS = dict(PROVIDER_BINDINGS)
# Local is a selectable route with its own switch. It is never a cloud account
# or a reason to ask a service about the models installed on this Mac.
ROUTE_BINDINGS = dict(PROVIDER_ROUTES)
ROLE_FIELDS = {"core": ("core",), "side": ("side",), "both": ("core", "side")}
ROLE_LABELS = {"core": "Core + subagents", "side": "Side agents", "both": "Both"}
ACTIONS = ("login", *ROLE_FIELDS)


def selected(profile, key):
    """Whether ``profile`` binds the provider ``key`` (an ``OPTIONS`` key) to any role."""
    binding = BINDINGS[key]
    return any((profile or {}).get(role) == binding for role in ROLE_FIELDS["both"])


def assigned_roles(profile, provider):
    core = profile.get("core") == provider
    side = profile.get("side") == provider
    if core and side:
        return "Core + subagents and side agents"
    if core:
        return ROLE_LABELS["core"]
    if side:
        return ROLE_LABELS["side"]
    return "Unassigned"


def synth_signed_in() -> bool:
    """Whether this person has a Synth account here, from local files alone."""
    from .auth_session.schema import AuthProvider, StatusRequest
    from .auth_session.service import AuthSessionService

    return AuthSessionService().status(StatusRequest(provider=AuthProvider.SYNTH)).authenticated


def reflection_signed_in() -> bool:
    """Whether a local Reflection API key is configured, from local files alone."""
    from . import reflection_sub

    return reflection_sub.is_connected()


def on_device_on() -> bool:
    """Whether the person lets agents use the models of this machine, from one local file."""
    from . import on_device

    return on_device.is_on()



def signed_in(provider: str) -> bool:
    """Whether the account of PROVIDER, an `OPTIONS` key, is signed in here."""
    if provider == "reflection":
        return reflection_signed_in()
    if provider == "local":
        return on_device_on()
    found = by_key(provider)
    if found is None:
        raise ValueError(f"unknown account {provider}")
    match found.connection:
        case Connection.SYNTH_SIGN_IN:
            return synth_signed_in()
        case Connection.CHATGPT_SIGN_IN:
            return codex().state == "Connected"
        case Connection.API_KEY:
            return key_account(found).state == "Connected"


def require_signed_in(provider: str) -> None:
    """Refuse the account behind the provider id PROVIDER while it is not connected. Synth answers for itself."""
    if provider == "on-device":
        if not on_device_on():
            raise ValueError("on_device_off")
        return
    if provider == "reflection-subscription":
        if not reflection_signed_in():
            raise ValueError("reflection_api_key_required")
        return
    found = by_provider(provider)
    if found is not None and found is not SYNTH and not signed_in(found.key):
        raise ValueError(found.sign_in_required)


def _auto_fallback_allowed(key: str) -> bool:
    """Paid BYOK API-key accounts (e.g. Morph, Reflection) require explicit selection; never silent fallback."""
    found = route_by_key(key)
    return found is None or found.connection is not Connection.API_KEY


def starting_profile(profile: Mapping) -> dict:
    """PROFILE for a new run: a role whose account is signed out starts on the account that is signed in."""
    connected_all = {name for key, name in BINDINGS.items() if signed_in(key)}
    waiting = {name for name in BINDINGS.values() if name not in connected_all}
    fallback = [name for key, name in BINDINGS.items() if name in connected_all and _auto_fallback_allowed(key)]
    # Local-only installations can start a thread without a cloud account. A role explicitly
    # set to on-device is never in 'waiting', even if the owner subsequently disables it.
    if not fallback and on_device_on():
        fallback.append("on-device")
    return {**profile, **{role: fallback[0] for role in ROLE_FIELDS["both"] if fallback and profile.get(role) in waiting}}


def core_scope(profile: Mapping, provider: str) -> str:
    """The roles that move when Core moves to PROVIDER: side agents come along if their own account is signed out."""
    side = next((key for key, name in ROUTE_BINDINGS.items() if name == profile.get("side")), None)
    return "core" if side in (None, provider, "local") or signed_in(side) else "both"


def assign(client, arguments, profile, revision):
    parts = arguments.split()
    if (
        len(parts) != 3
        or parts[0] != "set"
        or parts[1] not in ROUTE_BINDINGS
        or parts[2] not in ROLE_FIELDS
    ):
        raise ValueError(f"Usage: /providers set {'|'.join(ROUTE_BINDINGS)} core|side|both")
    if not revision:
        raise ValueError("No active profile")
    _, provider, scope = parts
    if provider in ("local", REFLECTION.key):
        require_signed_in(ROUTE_BINDINGS[provider])
    changes = dict.fromkeys(ROLE_FIELDS[scope], ROUTE_BINDINGS[provider])
    result = client.send(
        "configure", profile=profile | changes, expected_revision=revision
    )
    if not result["active"]:
        raise ValueError("Provider profile was not activated")
    return f"{ROLE_LABELS[scope]} · {ROUTE_BINDINGS[provider]}"


def picker_lines(futures, selected, profile=None, action="login"):
    lines = []
    for index, ((label, _, _), future) in enumerate(zip(OPTIONS, futures, strict=True)):
        facts = _state("Checking…")
        if future.done():
            error = future.exception()
            facts = (
                AccountUnavailable(AccountCheckFault.RAISED, why(error))
                if error is not None
                else future.result()
            )
        if isinstance(facts, AccountStatus):
            state, details = facts.state, facts.details
        elif isinstance(facts, AccountUnavailable):
            state, details = "Account unavailable", (("Status", facts.cause),)
        else:
            state = facts.state
            details = (
                (("Status", facts.reason),)
                if facts.reason
                else (("Principal", facts.principal), ("Model", facts.model))
            )
        lines.append(f"{'›' if index == selected else ' '} {label} · {state}")
        if index == selected:
            label_width = max((len(name) for name, _ in details), default=0)
            for name, value in details:
                lines.append(f"      {name:<{label_width}}   {value or 'Unavailable'}")
            if OPTIONS[index][1] == "synth":
                from .model_privacy import INKLING_RETENTION

                lines.append(f"      {INKLING_RETENTION.label} · {INKLING_RETENTION.summary}")
            if profile is not None:
                lines.append(
                    f"      Roles   {assigned_roles(profile, BINDINGS[OPTIONS[index][1]])}"
                )
    if profile is not None:
        labels = {"login": "Sign in", **ROLE_LABELS}
        lines.append(
            "  ".join(
                f"[{title}]" if name == action else title
                for name, title in labels.items()
            )
        )
    if action == "login":
        choice = f"/login {OPTIONS[selected][1]}"
    else:
        choice = f"Assign to {ROLE_LABELS[action]}"
    lines.append(f"↑↓ provider · ←→ action · Enter {choice} · Esc close")
    return lines
