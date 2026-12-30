"""Limits of every connected subscription, and which one pays for the next Core turn (SUB-616).

``/usage``, ``synth-code account --usage`` and the Mac app's usage popover draw one document,
``AccountUsageSummary.to_desktop_payload``. Each reading is complete, so no figure of an earlier
account or provider can stay behind. Reading limits sends GET requests only: it never starts a
model turn, asks for a grant, reserves money or changes the provider. A figure that was not
reported stays absent; it is never zero.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any

from .account_summary import local_time_text, parse_instant
from .accounting import cut_without_count
from .agent_accounts import CHATGPT, SYNTH, AgentAccount, by_provider, key_accounts
from .agent_labels import lost_answers_label
from .chatgpt_usage import UsageReadFault
from .labels import code_label
from .model_ui.rate_limits import AccountUsageSummary, RateLimitTracker
from .model_ui.rate_limits_schema import (
    CHATGPT_5H_WINDOW_SECONDS,
    CHATGPT_WEEKLY_WINDOW_SECONDS,
    AccountUsageState,
    RateLimitScope,
    RateLimitSnapshot,
    RateLimitSource,
    RateLimitsUpdatedEvent,
    RateLimitUpdateReason,
    SynthAllowanceSummary,
    UsageWindow,
    format_fraction_left,
    format_micros_usd,
    source_display_label,
)

__all__ = [
    "CHATGPT_PROVIDER", "SYNTH_PROVIDER", "SynthReadFault", "UsagePorts", "UsageReading",
    "chatgpt_limits", "command_text", "last_turn_price", "paying_account", "read_usage_document",
]

SYNTH_PROVIDER = SYNTH.provider
CHATGPT_PROVIDER = CHATGPT.provider
_NO_CORE = "none"


def paying_account(core: str | None) -> str | None:
    """The name of the account that pays for CORE; None when it is none that a person signs in to here."""
    account = by_provider(core)
    return None if account is None else account.label


class SynthReadFault(StrEnum):
    """Why the Synth account could not be asked at all."""

    SDK_MISSING = "Synth sign-in is not installed"
    SIGN_IN_UNREADABLE = "The saved Synth sign-in could not be read"


@dataclass(frozen=True, slots=True)
class UsagePorts:
    """The two account reads, in the shapes of ``account.account_status`` and ``chatgpt_limits``, and the
    connected accounts that report no limits."""

    synth: Callable[[], Mapping[str, Any] | SynthReadFault]
    chatgpt: Callable[[], Mapping[str, Any]]
    keyed: Callable[[], tuple[AgentAccount, ...]] = tuple

    @classmethod
    def live(cls) -> UsagePorts:
        return cls(synth=_live_synth, chatgpt=chatgpt_limits, keyed=connected_key_accounts)


def connected_key_accounts() -> tuple[AgentAccount, ...]:
    """The accounts that a stored key opens, while they are connected. Reads files only."""
    from .subscriptions import signed_in

    return tuple(account for account in key_accounts() if signed_in(account.key))


def chatgpt_limits(*, path: Path | None = None, opener: Any = None) -> Mapping[str, Any]:
    """Connection, plan, windows and, without windows, the cause: one GET."""
    from . import codex_sub, shoal

    try:
        auth = codex_sub.read_auth(path)
    except shoal.ShoalError as refused:
        if refused.code == "codex_auth_missing":
            return {"connected": False, "windows": [], "plan": None, "cause": None}
        cause = "The saved ChatGPT sign-in could not be read"
        return {"connected": True, "windows": [], "plan": None, "cause": cause}
    reply = codex_sub.account_usage_reply(auth, opener=opener)
    if not codex_sub.usage_session_current(auth, path):
        return {"connected": False, "windows": [], "plan": None, "cause": "ChatGPT sign-in changed"}
    windows = codex_sub._usage_windows(reply.rate_limit or {})
    fault = reply.fault or (None if windows else UsageReadFault.NOT_REPORTED)
    cause = None if fault is None else fault.cause
    return {"connected": True, "windows": windows, "plan": reply.plan, "cause": cause}


def _live_synth() -> Mapping[str, Any] | SynthReadFault:
    """A Synth account that cannot be read must not hide the ChatGPT limits."""
    from .account import account_status
    from .synth_authority import AuthorityRefused

    try:
        return account_status()
    except ImportError:
        return SynthReadFault.SDK_MISSING
    except (AuthorityRefused, OSError):
        return SynthReadFault.SIGN_IN_UNREADABLE


def _micros(value: object) -> int | None:
    if not isinstance(value, Mapping) or value.get("currency") != "USD":
        return None
    try:
        amount = Decimal(str(value.get("amount"))) * 1_000_000
    except InvalidOperation:
        return None
    return int(amount) if amount.is_finite() and amount >= 0 else None


def _unavailable(
    source: RateLimitSource, scope: RateLimitScope, observed_at: str, state: AccountUsageState,
    reason: str, allowance: SynthAllowanceSummary | None = None,
) -> RateLimitSnapshot:
    return RateLimitSnapshot(
        source, scope, observed_at, state, synth_allowance=allowance, unavailable_reason=reason,
        epoch=1,
    )


def synth_snapshot(
    status: Mapping[str, Any] | SynthReadFault, observed_at: str
) -> RateLimitSnapshot:
    """The Synth allowance from ``account.account_status``."""
    source = RateLimitSource.SYNTH
    if isinstance(status, SynthReadFault):
        return _unavailable(
            source, RateLimitScope(SYNTH_PROVIDER), observed_at, AccountUsageState.UNAVAILABLE,
            status.value,
        )
    if status.get("authenticated") is not True or status.get("usage_state") == "signed_out":
        scope = RateLimitScope(SYNTH_PROVIDER)
        return _unavailable(source, scope, observed_at, AccountUsageState.SIGNED_OUT, "Signed out")
    receipt = status.get("account")
    account = receipt if isinstance(receipt, Mapping) else {}
    scope = RateLimitScope(SYNTH_PROVIDER, organization=account.get("organization"))
    if "account_check" in status:
        from .account_check import AccountCheck

        reason = AccountCheck(status["account_check"]).cause
        return _unavailable(source, scope, observed_at, AccountUsageState.UNAVAILABLE, reason)
    usage = status.get("usage")
    funding = usage.get("funding") if isinstance(usage, Mapping) else None
    if not isinstance(funding, Mapping):
        return _unavailable(
            source, scope, observed_at, AccountUsageState.UNAVAILABLE, "Synth reported no usage"
        )
    included = funding.get("included_allowance")
    reported = included if isinstance(included, Mapping) else {}
    reload = status.get("auto_reload")
    reset_at = reported.get("reset_at")
    allowance = SynthAllowanceSummary(
        plan=account.get("plan") or funding.get("plan"),
        included_limit_micros=_micros(reported.get("limit")),
        included_used_micros=_micros(reported.get("used")),
        included_remaining_micros=_micros(reported.get("remaining")),
        purchased_credits_micros=_micros(funding.get("purchased_credits")),
        auto_reload_enabled=reload.get("enabled") if isinstance(reload, Mapping) else None,
        reset_at=reset_at if parse_instant(reset_at) is not None else None,
    )
    if allowance.included_remaining_micros is None:
        reason = "Synth reported no included allowance"
        return _unavailable(
            source, scope, observed_at, AccountUsageState.UNAVAILABLE, reason, allowance
        )
    spent = allowance.included_remaining_micros == 0
    return RateLimitSnapshot(
        source, scope, observed_at,
        AccountUsageState.EXHAUSTED if spent else AccountUsageState.CONNECTED,
        synth_allowance=allowance, epoch=1,
    )


def _window(row: Mapping[str, Any]) -> UsageWindow:
    seconds = row["seconds"]
    named = {
        CHATGPT_5H_WINDOW_SECONDS: ("5h", "5-hour"),
        CHATGPT_WEEKLY_WINDOW_SECONDS: ("7d", "Weekly"),
    }
    days, hours = divmod(seconds, 86_400)[0], seconds // 3_600
    identity, label = named.get(
        seconds, (f"{seconds}s", f"{days}-day" if seconds % 86_400 == 0 else f"{hours}-hour")
    )
    reset = row.get("reset")
    return UsageWindow(
        identity, label, seconds, remaining_fraction=row["remaining"] / 100,
        reset_at=None if reset is None else datetime.fromtimestamp(reset, UTC).isoformat(),
    )


def chatgpt_snapshot(limits: Mapping[str, Any], observed_at: str) -> RateLimitSnapshot:
    """The ChatGPT windows from ``chatgpt_limits``."""
    source = RateLimitSource.CHATGPT
    scope = RateLimitScope(CHATGPT_PROVIDER)
    if limits["connected"] is not True:
        return _unavailable(source, scope, observed_at, AccountUsageState.SIGNED_OUT, "Signed out")
    windows = tuple(_window(row) for row in limits["windows"])
    if not windows:
        return _unavailable(
            source, scope, observed_at, AccountUsageState.UNAVAILABLE, limits["cause"]
        )
    spent = any(window.is_exhausted for window in windows)
    return RateLimitSnapshot(
        source, scope, observed_at,
        AccountUsageState.EXHAUSTED if spent else AccountUsageState.CONNECTED,
        windows=windows, epoch=1,
    )


def last_turn_price(events: Sequence[Mapping[str, Any]], role: str) -> str | None:
    """What the last finished turn of ROLE cost, and the calls of it whose answer was lost and has no count."""
    last = next((event for event in reversed(events)
                 if event["kind"] == "turn.finished" and event["payload"].get("role") == role), None)
    if last is None:
        return None
    lost = lost_answers_label(last["payload"].get("repeated_calls") or 0)
    return " · ".join(filter(None, (_last_turn_price(events, role), lost))) or None


def _last_turn_price(events: Sequence[Mapping[str, Any]], role: str) -> str | None:
    """What the last finished turn of ROLE cost, by the provider that ran it.

    A turn on a ChatGPT subscription carries no price. For a provider without an account here the
    amount is not in the journal, so the label says that. None means nothing to add: no finished turn,
    its start is not in EVENTS, or it ran on Synth, where only the account's own row (`_price_label`)
    knows whether the allowance covers it. An answer that was cut off has no count, and that is said.
    """
    for event in reversed(events):
        if event["kind"] != "turn.finished" or event["payload"].get("role") != role:
            continue
        if cut_without_count(event["payload"]):
            return "Usage of the cut answer not reported"
        turn = event.get("turn")
        for start in events:
            row = start["payload"]
            if start["kind"] == "turn.reserved" and turn and (start.get("turn") or row.get("id")) == turn:
                match row.get("provider"):
                    case provider if provider == SYNTH_PROVIDER:
                        return None
                    case provider if provider == CHATGPT_PROVIDER:
                        return "Included in ChatGPT subscription"
                account = by_provider(row.get("provider"))
                return "Price not reported" if account is None else _billed_by(account)
        return None
    return None


def _billed_by(account: AgentAccount) -> str:
    return f"Billed by {account.label}"


def _price_label(source: RateLimitSource, allowance: SynthAllowanceSummary | None) -> str:
    """What a Core turn on this subscription costs, as far as the provider said."""
    if source is RateLimitSource.CHATGPT:
        return "Included in ChatGPT subscription"
    if allowance is not None and allowance.included_remaining_micros:
        return "Included in Synth allowance"
    return "Price not reported"


@dataclass(frozen=True, slots=True)
class UsageReading:
    """Every connected subscription at one moment. Choosing Core reads nothing again."""

    observed_at: str
    synth: RateLimitSnapshot
    chatgpt: RateLimitSnapshot
    chatgpt_plan: str | None
    keyed: tuple[AgentAccount, ...] = ()

    @classmethod
    def take(
        cls, ports: UsagePorts, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> UsageReading:
        observed_at = clock().isoformat()
        with ThreadPoolExecutor(1, thread_name_prefix="usage") as other:
            asked = other.submit(ports.chatgpt)  # A slow account does not delay the other's read.
            synth = ports.synth()
            chatgpt = asked.result()
        return cls(
            observed_at,
            synth_snapshot(synth, observed_at),
            chatgpt_snapshot(chatgpt, observed_at),
            chatgpt.get("plan"),
            ports.keyed(),
        )

    def tracker(self, core: str | None) -> RateLimitTracker:
        """The ring's state for the provider Core runs on; another provider never fills it."""
        tracker = RateLimitTracker(RateLimitScope(core or _NO_CORE))
        for snapshot in (self.synth, self.chatgpt):
            reason = (
                RateLimitUpdateReason.SIGNED_OUT
                if snapshot.state is AccountUsageState.SIGNED_OUT
                else RateLimitUpdateReason.REFRESH
            )
            tracker.apply_update(RateLimitsUpdatedEvent(snapshot, reason))
        return tracker

    def summary(self, core: str | None) -> AccountUsageSummary:
        return self.tracker(core).summary()

    def document(self, core: str | None, *, tz: tzinfo | None = None) -> dict[str, Any]:
        """What the Mac app draws. ``account_epoch`` belongs to the app and is not set here."""
        payload = self.summary(core).to_desktop_payload(tz)
        del payload["account_epoch"]
        payload["observed_at"] = self.observed_at
        plans = {RateLimitSource.SYNTH.value: self._synth_plan(),
                 RateLimitSource.CHATGPT.value: self.chatgpt_plan}
        for row in payload["connected_subscriptions"]:
            source = RateLimitSource(row["source"])
            row["plan"] = plans[source.value]
            row["price_label"] = _price_label(source, self.synth.synth_allowance)
        payload["key_accounts"] = [
            {"provider": account.provider, "label": account.label, "state": "connected",
             "is_active_core": account.provider == core, "price_label": _billed_by(account)}
            for account in self.keyed
        ]
        return payload

    def _synth_plan(self) -> str | None:
        allowance = self.synth.synth_allowance
        return code_label(allowance.plan) if allowance is not None and allowance.plan else None

    def lines(
        self, core: str | None, *, tz: tzinfo | None = None, now: datetime | None = None
    ) -> list[str]:
        """The same document as text. ``›`` marks the subscription Core uses."""
        moment = now or datetime.now(UTC)
        summary = self.summary(core)
        lines = [f"Usage · {_core_line(core)}"]
        for snapshot in summary.connected_subscriptions:
            is_core = snapshot.scope.provider == core
            plan = self._synth_plan() if snapshot is self.synth else self.chatgpt_plan
            title = " · ".join(filter(None, (source_display_label(snapshot.source), plan)))
            lines.append(f"{'›' if is_core else ' '} {title}")
            facts = _facts(snapshot, tz, moment)
            width = max(len(name) for name, _ in facts)
            lines.extend(f"      {name:<{width}}   {value}" for name, value in facts)
        for account in self.keyed:
            lines.append(f"{'›' if account.provider == core else ' '} {account.label}")
            lines.append(f"      Price   {_billed_by(account)}")
        read = parse_instant(self.observed_at)
        assert read is not None
        lines.append(f"Read {local_time_text(read, tz)}")
        return lines


def _core_line(core: str | None) -> str:
    if core is None:
        return "No session selected"
    return f"Core uses {paying_account(core) or core}"


def _reset(reset_at: str | None, tz: tzinfo | None, now: datetime) -> str:
    moment = parse_instant(reset_at)
    if moment is None:
        return "reset time not reported"
    if moment <= now:
        return "reset passed since this reading"
    return f"resets {local_time_text(moment, tz)}"


def _facts(
    snapshot: RateLimitSnapshot, tz: tzinfo | None, now: datetime
) -> list[tuple[str, str]]:
    facts: list[tuple[str, str]] = []
    if snapshot.unavailable_reason is not None:
        facts.append(("Limits", snapshot.unavailable_reason))
    if snapshot.state is AccountUsageState.SIGNED_OUT:
        return facts
    for window in snapshot.windows:
        if window.remaining_fraction is None and window.reset_at is None:
            facts.append((window.label, "Not reported"))
            continue
        left = "Not reported" if window.remaining_fraction is None else format_fraction_left(window.remaining_fraction)
        facts.append((window.label, f"{left} · {_reset(window.reset_at, tz, now)}"))
    allowance = snapshot.synth_allowance
    if allowance is not None:
        if allowance.included_remaining_micros is not None:
            left = format_micros_usd(allowance.included_remaining_micros)
            limit = allowance.included_limit_micros
            amount = f"{left} left" if limit is None else f"{left} of {format_micros_usd(limit)} left"
            facts.append(("Allowance", f"{amount} · {_reset(allowance.reset_at, tz, now)}"))
        credits = allowance.purchased_credits_micros
        facts.append(
            ("Credits", "Not reported" if credits is None else format_micros_usd(credits))
        )
    if snapshot.state is not AccountUsageState.UNAVAILABLE or allowance is not None:
        facts.append(("Price", _price_label(snapshot.source, allowance)))
    return facts


def command_text(core: str | None, *, as_json: bool) -> str:
    """The output of ``synth-code account --usage``."""
    if not as_json:
        return "\n".join(UsageReading.take(UsagePorts.live()).lines(core))
    from .account import usage_request_epoch

    epoch = usage_request_epoch()
    return json.dumps(read_usage_document(UsagePorts.live(), core, account_epoch=epoch))


def read_usage_document(
    ports: UsagePorts, core: str | None, *, account_epoch: int | None
) -> dict[str, Any]:
    """The document for one app request; the app fences late replies by the epoch it sent."""
    document = UsageReading.take(ports).document(core)
    if account_epoch is not None:
        document["account_epoch"] = account_epoch
    return document
