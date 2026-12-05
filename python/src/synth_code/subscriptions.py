"""Read displayable subscription facts on demand, without starting model turns."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from . import account
from .account_http import SERVICE_HTTP, AdapterCode, AdapterError, api
from .edition import beta_env

SERVICE_TIERS = ("standard", "fast", "ultrafast")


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
    if provider == "inkling-2-mini":
        return {provider: {"tier": "standard", "service_tiers": {"standard": "default"}}}
    raise ValueError("This provider does not expose selectable models")


@dataclass(frozen=True, slots=True)
class AccountStatus:
    state: str
    details: tuple[tuple[str, str], ...]


def synth():
    try:
        if (
            not beta_env("SYNTH_CODE_CUSTOMER_KEY")
            and not account.authority().status().authenticated
        ):
            return ("Signed out", "", "")
        base, token = account.customer()
        receipt = account.account_receipt(base, token)
    except ImportError:
        return ("Synth SDK unavailable", "", "")
    except AdapterError as exc:
        return (
            "Sign-in expired"
            if exc.kind == AdapterCode(SERVICE_HTTP, status=401)
            else "Account unavailable",
            "",
            "",
        )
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
        return "None"


@dataclass(frozen=True, slots=True)
class AllowanceUnavailable:
    code: AllowanceRefusal
    stage: str
    cause: str

    def render(self) -> str:
        return f"Unavailable ({self.code}: {self.cause})"


def allowance(base, token, organization) -> Allowance | NoIncludedAllowance | AllowanceUnavailable:
    """Included allowance from the billing balance, verified against the signed-in org."""
    from .enrollment import money, seconds

    try:
        funding, _ = api(base + "/v1/billing/balance", token)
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
            AllowanceRefusal.MALFORMED, "billing.balance.included_allowance", f"{type(exc).__name__}: {exc}"
        )
    return Allowance(remaining, limit, reset)


@dataclass(frozen=True)
class SlotStatus:
    state: str
    principal: str | None
    model: str | None
    reason: str | None = None


def synth_login(action="synth"):
    """Run Synth account sign-in; the only sign-in synth-code offers."""
    if action not in ("", "status", "synth", "synth device"):
        raise ValueError("Usage: /login [synth|synth device]")
    if action in ("", "status"):
        return synth().state
    import curses

    from .account import reauthenticate

    curses.def_prog_mode()
    curses.endwin()
    try:
        return reauthenticate(True if action == "synth device" else None)
    except ImportError:
        return "Install synth-code[synth] to sign in"
    except RuntimeError as error:
        # account.reauthenticate carries the refusal code: "Synth account sign-in failed: <code>".
        return str(error)
    except KeyboardInterrupt:
        return "Synth sign-in canceled"
    finally:
        curses.reset_prog_mode()


OPTIONS = (("Synth", "synth", synth),)


BINDINGS = {"synth": "inkling-2-mini"}
ROLE_FIELDS = {"core": ("core",), "side": ("side",), "both": ("core", "side")}
ROLE_LABELS = {"core": "Core + subagents", "side": "Side agents", "both": "Both"}
ACTIONS = ("login", *ROLE_FIELDS)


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


def assign(client, arguments, profile, revision):
    parts = arguments.split()
    if (
        len(parts) != 3
        or parts[0] != "set"
        or parts[1] not in BINDINGS
        or parts[2] not in ROLE_FIELDS
    ):
        raise ValueError("Usage: /providers set synth core|side|both")
    if not revision:
        raise ValueError("No active profile")
    _, provider, scope = parts
    changes = dict.fromkeys(ROLE_FIELDS[scope], BINDINGS[provider])
    result = client.send(
        "configure", profile=profile | changes, expected_revision=revision
    )
    if not result["active"]:
        raise ValueError("Provider profile was not activated")
    return f"{ROLE_LABELS[scope]} · {BINDINGS[provider]}"


def picker_lines(futures, selected, profile=None, action="login"):
    lines = []
    for index, ((label, _, _), future) in enumerate(zip(OPTIONS, futures, strict=True)):
        facts = ("Checking…", "", "")
        if future.done():
            facts = (
                ("Account unavailable", "", "")
                if future.exception()
                else future.result()
            )
        if isinstance(facts, AccountStatus):
            state, details = facts.state, facts.details
        elif isinstance(facts, SlotStatus):
            state = facts.state
            details = (
                (("Status", facts.reason),)
                if facts.reason
                else (("Principal", facts.principal), ("Model", facts.model))
            )
        else:
            state, email, plan = facts
            details = tuple(
                (name, value) for name, value in (("Email", email), ("Plan", plan)) if value
            )
        lines.append(f"{'›' if index == selected else ' '} {label} · {state}")
        if index == selected:
            label_width = max((len(name) for name, _ in details), default=0)
            for name, value in details:
                lines.append(f"      {name:<{label_width}}   {value or 'Unavailable'}")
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
