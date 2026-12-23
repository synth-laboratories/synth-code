"""Plain-words account summary for ``synth-code account`` and ``synth-code login`` (SYN-6701).

The terminal shows the signed-in organization, plan, Free allowance, purchased credits and
auto-reload; never IDs, scopes, limits, microcent caps or internal codes. The full receipt
stays behind ``--json``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any

from .labels import code_label

__all__ = [
    "FreeAllowance",
    "account_summary_lines",
    "free_usage_resumes_at",
    "local_time_text",
    "parse_instant",
]


def _usd(value: object) -> Decimal | None:
    if not isinstance(value, Mapping) or value.get("currency") != "USD":
        return None
    try:
        amount = Decimal(str(value.get("amount")))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


def parse_instant(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _dollars(amount: Decimal) -> str:
    return f"${amount.quantize(Decimal('0.01')):,}"


def local_time_text(moment: datetime, tz: tzinfo | None = None) -> str:
    """``Mon Dec 14, 7:00 AM EST`` in the machine's (or the given) time zone."""
    local = moment.astimezone(tz)
    hour = local.strftime("%I").lstrip("0") or "12"
    zone = local.strftime("%Z")
    text = f"{local:%a %b} {local.day}, {hour}:{local:%M %p}"
    return f"{text} {zone}" if zone else text


@dataclass(frozen=True, slots=True)
class FreeAllowance:
    """The weekly included allowance from a usage summary's ``funding`` block."""

    used: Decimal
    remaining: Decimal
    reset_at: datetime

    @classmethod
    def from_funding(cls, funding: object) -> FreeAllowance | None:
        if not isinstance(funding, Mapping):
            return None
        allowance = funding.get("included_allowance")
        if not isinstance(allowance, Mapping):
            return None
        used = _usd(allowance.get("used"))
        remaining = _usd(allowance.get("remaining"))
        reset_at = parse_instant(allowance.get("reset_at"))
        if used is None or remaining is None or reset_at is None:
            return None
        return cls(used=used, remaining=remaining, reset_at=reset_at)


def free_usage_resumes_at(funding: object) -> datetime | None:
    """When Inkling usage resumes, if the Free allowance is used up and nothing else funds it.

    ``None`` when usage is not paused or the funding could not be read; an unreadable read
    never blocks sign-in.
    """
    if not isinstance(funding, Mapping):
        return None
    allowance = FreeAllowance.from_funding(funding)
    if allowance is None or allowance.remaining > 0:
        return None
    available = _usd(funding.get("available"))
    if available is None or available > 0:
        return None
    return allowance.reset_at


def _funding(status: Mapping[str, Any]) -> Mapping[str, Any] | None:
    for holder in (status.get("usage"), (status.get("account") or {}).get("usage")):
        if isinstance(holder, Mapping) and isinstance(holder.get("funding"), Mapping):
            return holder["funding"]
    return None


def _auto_reload(status: Mapping[str, Any]) -> bool | None:
    for holder in (status.get("auto_reload"), (status.get("funding") or {}).get("auto_reload")):
        if isinstance(holder, Mapping) and isinstance(holder.get("enabled"), bool):
            return holder["enabled"]
    return None


def _organization(status: Mapping[str, Any]) -> str | None:
    account = status.get("account")
    if isinstance(account, Mapping) and isinstance(account.get("organization"), str):
        return account["organization"]
    if isinstance(status.get("organization"), str):
        return status["organization"]
    return None


def _plan(status: Mapping[str, Any], funding: Mapping[str, Any] | None) -> str | None:
    account = status.get("account")
    for plan in (
        account.get("plan") if isinstance(account, Mapping) else None,
        status.get("plan"),
        funding.get("plan") if funding is not None else None,
    ):
        if isinstance(plan, str) and plan:
            return code_label(plan)
    return None


def account_summary_lines(status: Mapping[str, Any], *, tz: tzinfo | None = None) -> list[str]:
    """The default ``synth-code account`` output: a few plain lines, no IDs or codes."""
    if not status.get("authenticated"):
        return ["Not signed in. Run `synth-code login` to sign in to Synth."]
    organization = _organization(status)
    lines = [
        "Signed in to Synth as " + organization
        if organization
        else "Signed in to Synth"
    ]
    funding = _funding(status)
    plan = _plan(status, funding)
    if plan:
        lines.append(f"Plan: {plan}")
    allowance = FreeAllowance.from_funding(funding)
    if allowance is not None:
        lines.append(
            f"Free usage this week: {_dollars(allowance.used)} used, "
            f"{_dollars(max(allowance.remaining, Decimal(0)))} left "
            f"· resets {local_time_text(allowance.reset_at, tz)}"
        )
    purchased = _usd(funding.get("purchased_credits")) if funding is not None else None
    if purchased is not None:
        lines.append(f"Purchased credits: {_dollars(purchased)}")
    reload = _auto_reload(status)
    if reload is not None:
        lines.append("Auto-reload: " + ("on" if reload else "off"))
    if "account_check" in status:
        from .account_check import AccountCheck

        check = AccountCheck(status["account_check"])
        again = "synth-code account" if check.passes else "synth-code account --json"
        lines.append(f"{check.cause}. Plan and usage are not known. Run `{again}` to check again.")
    elif (
        status.get("partial") is True
        or status.get("usage_state") not in (None, "ok")
        or status.get("account_details_errors")
        or status.get("auto_reload_error")
    ):
        lines.append(
            "Some account details could not be read. "
            "Run `synth-code account --json` for the full receipt."
        )
    return lines
